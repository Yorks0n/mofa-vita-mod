#!/usr/bin/env python3
"""One-shot builder: Switch Original NSP (v0 + 1.02 + Chengkong MOD) -> V2 Balanced PSV-Speed Pack.

Produces a complete 100% native 540p pure BC1/BC3 (0 PVRTC2) V2 Balanced asset pack
(~2.12 GiB, 2-volume MOFAPAK1, -53% vs HQ) plus optional Japanese add-on directly from
your own legally dumped Switch game files, without needing an intermediate 4.5 GiB HQ pack
or Windows-only SDK executables.

Dependencies (macOS / Linux):
  - Python 3.10+, Pillow
  - C compiler (clang/gcc) + liblz4 + libzstd (auto-compiles libv2tool.c)
  - ffmpeg (with libopus & libx264)
  - nstool or hactool (unless --romfs is already extracted)
  - 7z / unar / unrar (only if --mod points to a .rar archive instead of extracted romfs/)
"""
from __future__ import annotations

import argparse
import ctypes
import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PACKER_DIR = Path(__file__).resolve().parent
DEFAULT_REPO = PACKER_DIR.parents[1]
if str(PACKER_DIR) not in sys.path:
    sys.path.insert(0, str(PACKER_DIR))

import build_v2_assets as v2b
from native_helper import load_libv2tool

PROGRAM_ID = "010012a017f18000"
FONT_TITLES = {
    "0100000000000811": ("nintendo_udsg-r_std_003.bfttf",),
    "0100000000000814": ("nintendo_udsg-r_org_zh-cn_003.bfttf", "nintendo_udsg-r_ext_zh-cn_003.bfttf"),
}
REQUIRED_FONTS = (
    "nintendo_udsg-r_std_003.bfttf",
    "nintendo_udsg-r_org_zh-cn_003.bfttf",
    "nintendo_udsg-r_ext_zh-cn_003.bfttf",
)
ALTERED_ATLAS_BOUNDS = (960, 1080)

lib: ctypes.CDLL | None = None
MAX_WORKERS = min(8, os.cpu_count() or 8)
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


# ==============================================================================
# 0. Low-level helpers: PFS0/NSP, nstool/hactool, MZP, Ogg/Opus, BNTX, C codecs
# ==============================================================================

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def pfs0_entries(nsp_path: Path) -> list[tuple[str, int, int]]:
    """Return [(name, abs_offset, size)] from a Switch NSP (PFS0) file."""
    with nsp_path.open("rb") as f:
        hdr = f.read(16)
        if len(hdr) != 16:
            raise ValueError(f"Truncated NSP: {nsp_path}")
        magic, count, str_sz, _ = struct.unpack("<4sIII", hdr)
        if magic != b"PFS0" or not (0 < count <= 4096) or str_sz > 2 * 1024 * 1024:
            raise ValueError(f"Unsupported NSP header: {nsp_path}")
        table = f.read(count * 24)
        strings = f.read(str_sz)
        data_start = f.tell()
    out = []
    file_sz = nsp_path.stat().st_size
    for off, size, name_off, _ in struct.iter_unpack("<QQII", table):
        end_z = strings.index(b"\0", name_off)
        nm = strings[name_off:end_z].decode("ascii")
        if data_start + off + size > file_sz:
            raise ValueError(f"PFS0 member out of bounds: {nm}")
        out.append((nm, data_start + off, size))
    return out


def extract_largest_nca(nsp_path: Path, dst_nca: Path) -> Path:
    entries = [e for e in pfs0_entries(nsp_path) if e[0].endswith(".nca") and not e[0].endswith(".cnmt.nca")]
    if not entries:
        raise ValueError(f"No program NCA found inside {nsp_path}")
    nm, off, size = max(entries, key=lambda e: e[2])
    marker = dst_nca.with_suffix(".json")
    stamp = {"nsp": str(nsp_path.resolve()), "nsp_size": nsp_path.stat().st_size, "member": nm, "size": size}
    if marker.is_file() and dst_nca.is_file() and dst_nca.stat().st_size == size:
        if json.loads(marker.read_text("utf-8")) == stamp:
            print(f"  [cache] reusing {dst_nca.name} ({nm}, {size/1048576:.1f} MiB)", flush=True)
            return dst_nca
    print(f"  Extracting {nm} ({size/1048576:.1f} MiB) from {nsp_path.name} ...", flush=True)
    tmp = dst_nca.with_suffix(".partial")
    with nsp_path.open("rb") as src, tmp.open("wb") as dst:
        src.seek(off)
        rem = size
        while rem > 0:
            buf = src.read(min(16 * 1024 * 1024, rem))
            if not buf:
                raise ValueError(f"Truncated read from {nsp_path}")
            dst.write(buf)
            rem -= len(buf)
    tmp.replace(dst_nca)
    marker.write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
    return dst_nca


def detect_extractor(explicit: str | None) -> tuple[str, Path]:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            found = shutil.which(explicit)
            if not found:
                raise RuntimeError(f"Extractor not found: {explicit}")
            p = Path(found)
        kind = "nstool" if "nstool" in p.name.lower() else "hactool"
        return kind, p
    for name in ("nstool", "hactool"):
        found = shutil.which(name)
        if found:
            return name, Path(found)
    raise RuntimeError(
        "Neither 'nstool' nor 'hactool' found in PATH. Install nstool/hactool, pass --extractor, "
        "or pass an already-extracted RomFS directory via --romfs."
    )


def extract_merged_romfs(
    base_nsp: Path,
    update_nsp: Path,
    keys: Path,
    work_dir: Path,
    extractor_arg: str | None,
) -> Path:
    romfs_dir = work_dir / "romfs_base"
    done_marker = work_dir / "romfs_base.done.json"
    stamp = {
        "base": str(base_nsp.resolve()), "base_sz": base_nsp.stat().st_size,
        "upd": str(update_nsp.resolve()), "upd_sz": update_nsp.stat().st_size,
    }
    if done_marker.is_file() and (romfs_dir / "jallpac.mrg").is_file():
        if json.loads(done_marker.read_text("utf-8")) == stamp:
            print(f"[0/7] Reusing cached merged Switch RomFS at {romfs_dir}", flush=True)
            return romfs_dir

    kind, exe = detect_extractor(extractor_arg)
    print(f"[0/7] Extracting merged Switch RomFS via {kind} ({exe}) ...", flush=True)
    nca_dir = work_dir / "nca"
    nca_dir.mkdir(parents=True, exist_ok=True)
    base_nca = extract_largest_nca(base_nsp, nca_dir / "base.nca")
    upd_nca = extract_largest_nca(update_nsp, nca_dir / "update.nca")

    if romfs_dir.exists():
        shutil.rmtree(romfs_dir)
    romfs_dir.mkdir(parents=True, exist_ok=True)

    if kind == "nstool":
        cmd = [str(exe), "-k", str(keys), "--basenca", str(base_nca), "--part1", str(romfs_dir), str(upd_nca)]
    else:
        cmd = [str(exe), "-k", str(keys), "--disablekeywarns", "--suppresskeys",
               f"--basenca={base_nca}", f"--romfsdir={romfs_dir}", str(upd_nca)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"{kind} RomFS extraction failed:\n{res.stdout}\n{res.stderr}")
    for req in ("jallpac.mrg", "jallpachd.mrg", "allui.mrg", "witch.bfsar", "script_text.mrg"):
        if not (romfs_dir / req).is_file():
            raise RuntimeError(f"Extracted RomFS missing expected file: {req}")
    # Free ~20 GiB of temporary NCA copies once merged RomFS is verified
    if nca_dir.exists():
        shutil.rmtree(nca_dir)
    done_marker.write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
    print(f"  Merged RomFS ready: {romfs_dir}", flush=True)
    return romfs_dir


def resolve_mod_dir(mod_path: Path, work_dir: Path) -> Path:
    if mod_path.is_dir():
        if (mod_path / "allui.mrg").is_file() and (mod_path / "script_text.mrg").is_file():
            return mod_path
        for cand in mod_path.rglob("script_text.mrg"):
            if (cand.parent / "allui.mrg").is_file():
                return cand.parent
        raise ValueError(f"Cannot find romfs directory containing allui.mrg & script_text.mrg under {mod_path}")

    def _find_valid_mod(root: Path) -> Path | None:
        for cand in root.rglob("script_text.mrg"):
            ui = cand.parent / "allui.mrg"
            if cand.stat().st_size > 1024 and ui.is_file() and ui.stat().st_size > 1024:
                return cand.parent
        return None

    # Archive (.rar / .zip / .7z)
    out = work_dir / "mod_extracted"
    found_cached = _find_valid_mod(out) if out.is_dir() else None
    if found_cached is not None:
        return found_cached
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    suf = mod_path.suffix.lower()
    if suf == ".zip":
        with zipfile.ZipFile(mod_path) as zf:
            zf.extractall(out)
    else:
        candidates = []
        for tname in ("bsdtar", "unar", "unrar", "7zz", "7z"):
            t = shutil.which(tname)
            if not t:
                continue
            if tname == "bsdtar":
                candidates.append([t, "-xf", str(mod_path), "-C", str(out)])
            elif tname == "unar":
                candidates.append([t, "-f", "-o", str(out), str(mod_path)])
            elif tname == "unrar":
                candidates.append([t, "x", "-y", str(mod_path), str(out) + os.sep])
            else:
                candidates.append([t, "x", "-y", f"-o{out}", str(mod_path)])
        if not candidates:
            raise RuntimeError(
                f"Need 'bsdtar', 'unar', 'unrar', or '7zz' to extract {mod_path.name} "
                f"(or extract manually and pass the romfs directory)"
            )
        last_err = ""
        ok = False
        for cmd in candidates:
            if out.exists():
                shutil.rmtree(out)
            out.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and _find_valid_mod(out) is not None:
                ok = True
                break
            last_err = f"{' '.join(cmd)} -> rc={res.returncode}: {res.stderr.strip()}"
        if not ok:
            raise RuntimeError(f"Failed to extract {mod_path.name} (RAR5 requires bsdtar/unar/unrar/7zz).\n{last_err}")
    res_dir = _find_valid_mod(out)
    if res_dir is not None:
        return res_dir
    raise ValueError(f"Extracted MOD archive {mod_path} does not contain valid allui.mrg & script_text.mrg")


def resolve_fonts(fonts_dir: Path | None, firmware_dir: Path | None, keys: Path | None,
                  work_dir: Path, extractor_arg: str | None) -> Path:
    if fonts_dir is not None:
        for fn in REQUIRED_FONTS:
            if not (fonts_dir / fn).is_file():
                raise ValueError(f"--fonts-dir missing required Switch shared font: {fn}")
        return fonts_dir
    if firmware_dir is None or keys is None:
        raise ValueError("Provide either --fonts-dir (with the 3 Switch .bfttf shared fonts) or --firmware + --keys")
    out = work_dir / "fonts"
    if all((out / fn).is_file() for fn in REQUIRED_FONTS):
        return out
    out.mkdir(parents=True, exist_ok=True)
    kind, exe = detect_extractor(extractor_arg)
    candidates = [p / "00" if p.is_dir() else p for p in sorted(firmware_dir.iterdir())]
    candidates = [p for p in candidates if p.is_file()]
    found_titles = set()
    for path in candidates:
        if len(found_titles) == len(FONT_TITLES):
            break
        cmd = [str(exe), "-k", str(keys), str(path)] if kind == "nstool" else [str(exe), "-k", str(keys), "-i", str(path)]
        res = subprocess.run(cmd, capture_output=True, text=True)
        m = re.search(r"(?:Title ID|Program I[dD]|ProgID)\s*:\s*(?:0x)?(010000000000081[14])", res.stdout, re.I)
        if not m:
            continue
        tid = m.group(1).lower()
        if tid in found_titles:
            continue
        if kind == "nstool":
            ecmd = [str(exe), "-k", str(keys), "--part0", str(out), str(path)]
        else:
            ecmd = [str(exe), "-k", str(keys), f"--romfsdir={out}", str(path)]
        subprocess.run(ecmd, check=True, capture_output=True)
        if all((out / fn).is_file() for fn in FONT_TITLES[tid]):
            found_titles.add(tid)
    for fn in REQUIRED_FONTS:
        if not (out / fn).is_file():
            raise RuntimeError(f"Switch firmware at {firmware_dir} is missing required shared font: {fn}")
    return out


# ==============================================================================
# 1. Switch archive & BNTX image decoding (pure Python + Pillow + C libv2tool)
# ==============================================================================

def unpack_nx_simple(data: bytes) -> bytes:
    if len(data) >= 16 and data[:4] in (b"NXCX", b"NXGX"):
        clen = struct.unpack_from("<I", data, 8)[0]
        return zlib.decompress(data[16 : 16 + clen], 31 if data[:4] == b"NXGX" else 15)
    return data


def unpack_mzp(data: bytes) -> list[bytes]:
    assert data[:6] == b"mrgd00"
    count = struct.unpack_from("<H", data, 6)[0]
    base = 8 + count * 8
    blocks = []
    for i in range(count):
        sector, off, sectors, low = struct.unpack_from("<4H", data, 8 + i * 8)
        if sector == 65535:
            continue
        start = base + (sector << 11) + (off & 4095) + ((off >> 12) << 27)
        size = low if sectors == 0 else ((sectors - 1) // 32) * 65536 + low
        blocks.append(data[start : start + size])
    return blocks


def pack_mzp(blocks: list[bytes]) -> bytes:
    header = bytearray(b"mrgd00" + struct.pack("<H", len(blocks)) + bytes(len(blocks) * 8))
    payload = bytearray()
    for i, blk in enumerate(blocks):
        off, sz = len(payload), len(blk)
        large, low = divmod(sz, 65536)
        struct.pack_into("<4H", header, 8 + i * 8, off // 2048, off % 2048,
                         large * 32 + 1 if large else 0, low)
        payload.extend(blk)
    return bytes(header + payload)


def iter_leaves(data: bytes):
    data = unpack_nx_simple(data)
    if data[:6] != b"mrgd00":
        yield data
        return
    for blk in unpack_mzp(data):
        yield from iter_leaves(blk)


def decode_bntx_textures(data: bytes) -> list[tuple[int, str, Image.Image, str]]:
    """Decode BNTX (or raw PNG/JPG/DDS) using C Tegra deswizzle + C BC4 + Pillow DDS."""
    assert lib is not None
    if data[:4] != b"BNTX":
        if data.startswith((b"\x89PNG", b"\xff\xd8", b"DDS ")):
            return [(0, "", Image.open(io.BytesIO(data)).convert("RGBA"), "raster")]
        return []
    assert data[32:36] == b"NX  "
    count = struct.unpack_from("<I", data, 36)[0]
    table = struct.unpack_from("<Q", data, 40)[0]
    results = []
    bpb_map = {
        0x0b01: 4, 0x0b06: 4, 0x0201: 1,
        0x1a01: 8, 0x1a06: 8,
        0x1c01: 16, 0x1c06: 16,
        0x1d01: 8,
        0x2001: 16, 0x2006: 16,
    }
    for k in range(count):
        p = struct.unpack_from("<Q", data, table + k * 8)[0]
        assert data[p : p + 4] == b"BRTI"
        fmt = struct.unpack_from("<I", data, p + 28)[0]
        w, h = struct.unpack_from("<II", data, p + 36)
        mode = struct.unpack_from("<H", data, p + 18)[0]
        bh = 1 << (struct.unpack_from("<I", data, p + 52)[0] & 7)
        nameptr = struct.unpack_from("<Q", data, p + 96)[0]
        nlen = struct.unpack_from("<H", data, nameptr)[0]
        tname = data[nameptr + 2 : nameptr + 2 + nlen].decode("utf-8", "replace")
        ptr = struct.unpack_from("<Q", data, p + 112)[0]
        off = struct.unpack_from("<Q", data, ptr)[0]
        bpb = bpb_map[fmt]
        block = 1 if fmt in (0x0b01, 0x0b06, 0x0201) else 4
        wb, hb = (w + block - 1) // block, (h + block - 1) // block
        lin_len = wb * hb * bpb
        if mode == 1:
            linear = data[off : off + lin_len]
        else:
            dst = ctypes.create_string_buffer(lin_len)
            rc = lib.v2_tegra_deswizzle(data[off:], len(data) - off, dst, wb, hb, bpb, bh)
            if rc != 0:
                raise RuntimeError(f"Tegra deswizzle failed (rc={rc}, fmt={hex(fmt)}, {w}x{h})")
            linear = dst.raw
        if block == 1:
            im = Image.frombytes("L" if bpb == 1 else "RGBA", (w, h), linear).convert("RGBA")
        elif fmt == 0x1d01:
            rgba = ctypes.create_string_buffer(w * h * 4)
            lib.v2_decode_bc4(linear, w, h, rgba)
            im = Image.frombytes("RGBA", (w, h), rgba.raw)
        else:
            fourcc = b"DX10" if fmt in (0x2001, 0x2006) else (b"DXT1" if bpb == 8 else b"DXT5")
            words = ([124, 0x81007, h, w, len(linear), 0, 0] + [0] * 11
                     + [32, 4, int.from_bytes(fourcc, "little"), 0, 0, 0, 0, 0]
                     + [0x1000, 0, 0, 0, 0])
            hdr = b"DDS " + struct.pack("<31I", *words)
            if fourcc == b"DX10":
                hdr += struct.pack("<5I", 98, 3, 0, 1, 0)
            im = Image.open(io.BytesIO(hdr + linear)).convert("RGBA")
        results.append((k, tname, im, hex(fmt)))
    return results


def c_resize_lanczos3(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    assert lib is not None
    if im.size == size:
        return im.copy()
    im = im.convert("RGBA")
    sw, sh = im.size
    dw, dh = size
    dst = ctypes.create_string_buffer(dw * dh * 4)
    rc = lib.v2_resize_lanczos3_rgba(im.tobytes(), sw, sh, dst, dw, dh)
    if rc != 0:
        raise RuntimeError(f"v2_resize_lanczos3_rgba failed: {rc}")
    return Image.frombytes("RGBA", (dw, dh), dst.raw)


def c_encode_kimg_gxt(im: Image.Image, logical: tuple[int, int], force_bc3: bool = False) -> tuple[bytes, int, int]:
    """Encode RGBA image to KIMG(codec=9) + Vita swizzled BC1/BC3 GXT with POT dead-zone zero-fill."""
    assert lib is not None
    im = im.convert("RGBA")
    w, h = im.size
    bw = 4
    while bw < w:
        bw <<= 1
    bh = 4
    while bh < h:
        bh <<= 1
    cap = 64 + (bw // 4) * (bh // 4) * 16
    out = ctypes.create_string_buffer(cap)
    fmt = ctypes.c_uint32()
    n = lib.v2_encode_gxt_dxt(im.tobytes(), w, h, 1 if force_bc3 else 0, out, cap, ctypes.byref(fmt))
    if n <= 0:
        raise RuntimeError(f"v2_encode_gxt_dxt failed: {n} ({w}x{h})")
    gxt = out.raw[:n]
    kimg = struct.pack("<4s7I", b"KIMG", 1, logical[0], logical[1], w, h, 9, len(gxt)) + gxt
    return kimg, fmt.value, len(gxt) - 64


def encode_portable_kimg(im: Image.Image, logical: tuple[int, int], *, srgb: bool = True,
                         force_png: bool = False, quality: int = 88) -> bytes:
    im = im.convert("RGBA")
    w, h = im.size
    factor = min(1.0, 960.0 / w, 540.0 / h)
    nw, nh = max(1, round(w * factor)), max(1, round(h * factor))
    if (nw, nh) != (w, h):
        im = c_resize_lanczos3(im, (nw, nh))
    has_alpha = im.getchannel("A").getextrema() != (255, 255)
    use_png = has_alpha or force_png or not srgb
    buf = io.BytesIO()
    if use_png:
        save_im = im if has_alpha else im.convert("RGB")
        save_im.save(buf, "PNG", compress_level=9, optimize=True)
        enc = 7  # Vita native encoded-UNORM PNG
    else:
        im.convert("RGB").save(buf, "JPEG", quality=quality, subsampling=2, optimize=True, progressive=False)
        enc = 1
    payload = buf.getvalue()
    return struct.pack("<4s7I", b"KIMG", 1, logical[0], logical[1], im.width, im.height, enc, len(payload)) + payload


class SwitchArchive:
    """Thread-safe reader for Switch RomFS .hed/.nam/.mrg archives (using pread)."""
    def __init__(self, romfs: Path, name: str):
        self.name = name
        self.mrg_path = romfs / f"{name}.mrg"
        hed_bytes = (romfs / f"{name}.hed").read_bytes()
        self.rows: list[tuple[int, int, int]] = []
        for s, c, d in struct.iter_unpack("<IHH", hed_bytes):
            if s == 0xFFFFFFFF:
                break
            self.rows.append((s, c, d))
        nam_path = romfs / f"{name}.nam"
        nam_bytes = nam_path.read_bytes() if nam_path.is_file() else b""
        self.names: list[str] = []
        self.by_stem: dict[str, int] = {}
        for i in range(len(self.rows)):
            if (i + 1) * 32 <= len(nam_bytes):
                nm = nam_bytes[i * 32 : (i + 1) * 32].split(b"\0", 1)[0].split(b"\r", 1)[0].decode("ascii", "replace")
            else:
                nm = str(i)
            self.names.append(nm)
            stem = nm.rsplit(".", 1)[0]
            self.by_stem.setdefault(stem, i)
        self.thumb_start = next((i for i, nm in enumerate(self.names) if nm.startswith("THUMSP_TOP.")), len(self.names))
        self.fd = os.open(self.mrg_path, os.O_RDONLY)

    def read_raw(self, idx: int) -> bytes:
        s, c, _ = self.rows[idx]
        if c == 0:
            return b""
        return os.pread(self.fd, c * 2048, s * 2048)

    def read_single_image(self, idx: int) -> tuple[Image.Image, str]:
        raw = self.read_raw(idx)
        imgs = []
        for leaf in iter_leaves(raw):
            for _, _, im, fmt in decode_bntx_textures(leaf):
                imgs.append((im, fmt))
        if len(imgs) != 1:
            raise RuntimeError(f"Expected 1 texture in {self.name}:{idx} ({self.names[idx]}), got {len(imgs)}")
        return imgs[0]

    def close(self):
        os.close(self.fd)


# ==============================================================================
# 2. Nintendo Opus -> Ogg Opus remux & KAUDMRG1 audio banks
# ==============================================================================

def _make_ogg_crc_table() -> tuple[int, ...]:
    tbl = []
    for byte in range(256):
        v = byte << 24
        for _ in range(8):
            v = ((v << 1) ^ (0x04C11DB7 if v & 0x80000000 else 0)) & 0xFFFFFFFF
        tbl.append(v)
    return tuple(tbl)

_OGG_CRC_TBL = _make_ogg_crc_table()


def ogg_crc(data: bytes | bytearray) -> int:
    v = 0
    for b in data:
        v = ((v << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TBL[(v >> 24) ^ b]
    return v


def opus_packet_samples(pkt: bytes) -> int:
    toc = pkt[0]
    cfg, code = toc >> 3, toc & 3
    if cfg < 12:
        pf = (480, 960, 1920, 2880)[cfg & 3]
    elif cfg < 16:
        pf = 480 << (cfg & 1)
    else:
        pf = 120 << (cfg & 3)
    cnt = 1 if code == 0 else (2 if code < 3 else (pkt[1] & 63))
    return cnt * pf


def nopus_to_ogg(data: bytes) -> tuple[bytes, int]:
    assert struct.unpack_from("<I", data)[0] == 0x80000001 and len(data) >= 32
    channels = data[9]
    rate, off = struct.unpack_from("<II", data, 12)
    preskip = struct.unpack_from("<I", data, 28)[0]
    assert rate == 48000 and channels in (1, 2)
    assert struct.unpack_from("<I", data, off)[0] == 0x80000004
    end = off + 8 + struct.unpack_from("<I", data, off + 4)[0]
    pos, packets = off + 8, []
    while pos < end:
        sz = struct.unpack_from(">I", data, pos)[0]
        pos += 8
        packets.append(data[pos : pos + sz])
        pos += sz

    out, seq, gp = bytearray(), 0, 0
    def add_page(content: bytes, granule: int, flags: int = 0):
        nonlocal seq
        lacing = bytes([255] * (len(content) // 255) + [len(content) % 255])
        hdr = struct.pack("<4sBBQIIIB", b"OggS", 0, flags, granule, 0x4B4E4946, seq, 0, len(lacing))
        rec = bytearray(hdr + lacing + content)
        struct.pack_into("<I", rec, 22, ogg_crc(rec))
        out.extend(rec)
        seq += 1

    add_page(struct.pack("<8sBBHIhB", b"OpusHead", 1, channels, preskip, 48000, 0, 0), 0, 2)
    vendor = b"mofa-vita v2 converter"
    add_page(b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0), 0)
    for idx, pkt in enumerate(packets):
        gp += opus_packet_samples(pkt)
        add_page(pkt, gp, 4 if idx == len(packets) - 1 else 0)
    return bytes(out), channels


def make_bgm_lead(ogg_data: bytes) -> bytes:
    """Create bounded 3-5s M10 opening sidecar (KBGMST1) for instant title BGM startup."""
    pos, preskip, best, seq = 0, None, None, 0
    while pos + 27 <= len(ogg_data) and pos < 256 * 1024:
        head = ogg_data[pos : pos + 27]
        assert head[:5] == b"OggS\0"
        cnt = head[26]
        lace = ogg_data[pos + 27 : pos + 27 + cnt]
        end = pos + 27 + cnt + sum(lace)
        gp = struct.unpack_from("<Q", head, 6)[0]
        payload = ogg_data[pos + 27 + cnt : end]
        if preskip is None:
            preskip = struct.unpack_from("<H", payload, 10)[0]
        frames = gp - preskip if gp != 0xFFFFFFFFFFFFFFFF else -1
        if frames > 5 * 48000:
            break
        if 3 * 48000 <= frames <= 5 * 48000 and lace and lace[-1] < 255 and end <= 256 * 1024:
            best = (pos, end, frames)
        pos = end
        seq += 1
    assert best is not None, "Could not build M10.bgmstart.mrg opening lead"
    start, end, frames = best
    lead = bytearray(ogg_data[:end])
    lead[start + 5] |= 4  # EOS flag
    lead[start + 22 : start + 26] = bytes(4)
    struct.pack_into("<I", lead, start + 22, ogg_crc(lead[start:end]))
    return struct.pack("<8sQII", b"KBGMST1\0", len(ogg_data), frames, len(lead)) + bytes(lead)


def pack_kaudmrg1(members: dict[str, bytes], dst_path: Path):
    items = sorted(members.items())
    index = bytearray()
    cursor = 16 + 40 * len(items)
    for nm, data in items:
        nb = nm.encode("ascii")
        assert len(nb) < 32
        index.extend(nb.ljust(32, b"\0") + struct.pack("<II", cursor, len(data)))
        cursor += len(data)
    with dst_path.open("wb") as f:
        f.write(struct.pack("<8sII", b"KAUDMRG1", len(items), zlib.crc32(index)))
        f.write(index)
        for _, data in items:
            f.write(data)


# ==============================================================================
# 3. Direct files, parts, movies, audio banks, UI, savethumb, stories, JA add-on
# ==============================================================================

def load_strip_names(repo: Path) -> frozenset[str]:
    bundle = repo / "knife/knife/data/exe_tables_witch.bin"
    raw = zlib.decompress(bundle.read_bytes())
    assert raw[:4] == b"KXT0"
    pos, segs = 40, []
    for _ in range(struct.unpack_from("<I", raw, 36)[0]):
        addr, sz = struct.unpack_from("<QI", raw, pos)
        pos += 12
        segs.append((addr, raw[pos : pos + sz]))
        pos += sz
    def rd(addr, sz):
        for st, d in segs:
            if st <= addr and addr + sz <= st + len(d):
                return d[addr - st : addr - st + sz]
        raise KeyError(hex(addr))
    return frozenset(
        rd(0x4049A0 + 32 * i, 32).split(b"\0", 1)[0].decode("ascii")
        for i in range(10821)
        if rd(0x2F1068 + 72 * i + 67, 1)[0] & 2
    )


def load_cgtab_names(repo: Path) -> set[str]:
    txt = (repo / "knife/knife/src/ui/witch/cgtab.rs").read_text("utf-8")
    return set(re.findall(r'p\("(IMG[0-9A-Za-z_]+)"', txt))


def build_direct_parts_and_movies(romfs: Path, mod_dir: Path, fonts_dir: Path, repo: Path,
                                  staging: Path, work_dir: Path):
    t0 = time.time()
    print("[1/7] Building direct files, scripts, fonts, parts, and 540p movies ...", flush=True)
    sr = repo / "tools/source_replay"

    # 1a. Direct RomFS & MOD files
    for rel in (
        "allscr.mrg", "exfont_nx01.bffnt", "en/HelveticaNeueLTGEO-55Roman.otf",
        "corp.tga", "saveicon_en.tga", "saveicon_zc.tga",
    ):
        src = romfs / rel
        dst = staging / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # Shaders
    shader_dst = staging / "shader"
    shader_dst.mkdir(parents=True, exist_ok=True)
    for p in sorted((romfs / "shader").glob("*.bnsh")):
        shutil.copy2(p, shader_dst / p.name)

    # MOD font + slimmed EN/ZC script_text.mrg
    (staging / "zc").mkdir(parents=True, exist_ok=True)
    shutil.copy2(mod_dir / "zc/arshanghaisonggbpro_lt.otf", staging / "zc/arshanghaisonggbpro_lt.otf")
    mod_script_blocks = unpack_mzp((mod_dir / "script_text.mrg").read_bytes())
    assert len(mod_script_blocks) == 10, f"Unexpected MOD script_text.mrg blocks: {len(mod_script_blocks)}"
    (staging / "script_text.mrg").write_bytes(pack_mzp(mod_script_blocks[2:6]))

    # Language profile + 3 Switch shared BFTTF fonts
    shutil.copy2(sr / "language-profile.txt", staging / "language-profile.txt")
    for fn in REQUIRED_FONTS:
        shutil.copy2(fonts_dir / fn, staging / fn)

    # 1b. parts.hed + parts.mrg (2 Switch boot images + 2 repo credit-intro PNGs)
    parts_sw = SwitchArchive(romfs, "parts")
    part_entries = []
    for idx in (0, 1):
        im, fmt = parts_sw.read_single_image(idx)
        kimg = encode_portable_kimg(im, im.size, srgb=fmt not in ("0x201", "0x1d01", "0x2001", "0x1a01", "0x1c01"), force_png=False)
        comp = zlib.compress(kimg, 9)
        wrapped = struct.pack("<4sIII", b"NXCX", len(kimg), len(comp), 0) + comp
        part_entries.append((wrapped, (len(kimg) + 2047) // 2048))
    parts_sw.close()

    credit_dir = repo / "vita_asset_pipeline/production/tools/credit-intro"
    for cname in ("credit_1_supporters.png", "credit_2_special_thanks.png"):
        png_bytes = (credit_dir / cname).read_bytes()
        with Image.open(io.BytesIO(png_bytes)) as cim:
            cw, ch = cim.size
        kimg = struct.pack("<4s7I", b"KIMG", 1, 1920, 1080, cw, ch, 7, len(png_bytes)) + png_bytes
        comp = zlib.compress(kimg, 9)
        wrapped = struct.pack("<4sIII", b"NXCX", len(kimg), len(comp), 0) + comp
        part_entries.append((wrapped, (len(kimg) + 2047) // 2048))

    pmrg = bytearray()
    phed = bytearray()
    for data, unp_sec in part_entries:
        sec_off = len(pmrg) // 2048
        sec_cnt = (len(data) + 2047) // 2048
        phed.extend(struct.pack("<IHH", sec_off, sec_cnt, unp_sec))
        pmrg.extend(data)
        pmrg.extend(bytes(sec_cnt * 2048 - len(data)))
    phed.extend(struct.pack("<IHH", 0xFFFFFFFF, 0xFFFF, 0xFFFF))
    (staging / "parts.hed").write_bytes(phed)
    (staging / "parts.mrg").write_bytes(pmrg)

    # 1c. Movies (cached in work_dir/movies_cache)
    movie_cache = work_dir / "movies_cache"
    movie_cache.mkdir(parents=True, exist_ok=True)
    (staging / "movie").mkdir(parents=True, exist_ok=True)

    # logo.mp4 (copied directly or scaled to 540p if >960px wide)
    logo_src = romfs / "movie/logo.mp4"
    logo_dst = movie_cache / "logo.mp4"
    if not logo_dst.is_file():
        subprocess.run([
            FFMPEG, "-nostdin", "-y", "-v", "error", "-i", str(logo_src),
            "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "-1",
            "-vf", "scale=960:540:flags=lanczos", "-c:v", "libx264", "-preset", "medium",
            "-crf", "22", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
            str(logo_dst),
        ], check=True)
    shutil.copy2(logo_dst, staging / "movie/logo.mp4")

    for mname in ("opening_en.mp4", "opening_zc.mp4"):
        msrc = romfs / "movie" / mname
        mdst = movie_cache / mname
        if not mdst.is_file():
            print(f"  Transcoding movie/{mname} -> 960x540 H.264 ...", flush=True)
            subprocess.run([
                FFMPEG, "-nostdin", "-y", "-v", "error", "-i", str(msrc),
                "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "-1",
                "-vf", "scale=960:540:flags=lanczos", "-c:v", "libx264", "-preset", "medium",
                "-crf", "22", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
                str(mdst),
            ], check=True)
        shutil.copy2(mdst, staging / "movie" / mname)

    print(f"  Direct files + parts + movies done in {time.time()-t0:.1f}s", flush=True)


def build_audio_banks(romfs: Path, source_contract: dict, staging: Path, work_dir: Path) -> list[dict]:
    """Build voice.mrg (9,406), bgm.mrg (64 + M10 lead), and se.mrg (KSEMRG1) from Switch RomFS."""
    t0 = time.time()
    print("[2/7] Building voice.mrg, bgm.mrg, and se.mrg from Switch audio ...", flush=True)
    audio_cache = work_dir / "audio_cache"
    audio_cache.mkdir(parents=True, exist_ok=True)
    stream_dir = romfs / "stream"
    stream_rows: list[dict] = []

    def encode_one(name: str) -> tuple[str, bytes]:
        cached = audio_cache / name
        if cached.is_file() and cached.stat().st_size > 64:
            return name, cached.read_bytes()
        src = stream_dir / Path(name).with_suffix(".opus")
        ogg_in, ch = nopus_to_ogg(src.read_bytes())
        bitrate = "48k" if ch == 1 else "80k"
        res = subprocess.run([
            FFMPEG, "-nostdin", "-v", "error", "-i", "pipe:0", "-map_metadata", "-1",
            "-c:a", "libopus", "-b:a", bitrate, "-vbr", "on", "-compression_level", "8",
            "-application", "audio", "-ar", "48000", "-f", "ogg", "pipe:1",
        ], input=ogg_in, capture_output=True, check=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_bytes(res.stdout)
        tmp.replace(cached)
        return name, res.stdout

    for bank_name in ("voice.mrg", "bgm.mrg"):
        names = source_contract["banks"][bank_name]
        to_encode = [n for n in names if not n.endswith(".bgmstart.mrg")]
        members: dict[str, bytes] = {}
        done = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            for nm, data in pool.map(encode_one, to_encode):
                members[nm] = data
                stream_rows.append({"path": "stream/" + nm, "bytes": len(data), "sha256": sha256_bytes(data)})
                done += 1
                if done % 2000 == 0 or done == len(to_encode):
                    print(f"  {bank_name}: {done}/{len(to_encode)} streams ready", flush=True)
        if "M10.bgmstart.mrg" in names:
            lead = make_bgm_lead(members["M10.ogg"])
            members["M10.bgmstart.mrg"] = lead
            stream_rows.append({"path": "stream/M10.bgmstart.mrg", "bytes": len(lead), "sha256": sha256_bytes(lead)})
        pack_kaudmrg1(members, staging / bank_name)
        print(f"  {bank_name}: {(staging / bank_name).stat().st_size / 1048576:.2f} MiB ({len(members)} members)", flush=True)

    # se.mrg directly from Switch witch.bfsar via build_v2_assets.build_se_mrg!
    class _RomfsBfsarAdapter:
        def read(self, rel: str) -> bytes:
            return (romfs / rel).read_bytes()

    v2b.build_se_mrg(_RomfsBfsarAdapter(), staging / "se.mrg")
    print(f"  All 3 audio banks done in {time.time()-t0:.1f}s", flush=True)
    return stream_rows


def _slim_4strip_kimg(kimg: bytes) -> bytes:
    magic, ver, lw, lh, w, h, enc, sz = struct.unpack_from("<4s7I", kimg)
    assert magic == b"KIMG" and ver == 1 and h % 4 == 0 and lh % 4 == 0
    with Image.open(io.BytesIO(kimg[32 : 32 + sz])) as im:
        cropped = im.convert("RGBA").crop((0, h // 4, w, 3 * h // 4))
        buf = io.BytesIO()
        cropped.save(buf, "PNG", compress_level=9)
        payload = buf.getvalue()
    return struct.pack("<4s7I", b"KIMG", 1, lw, lh // 2, w, h // 2, 7, len(payload)) + payload


def _make_language_plate_kimg(kimg: bytes, font_path: Path) -> bytes:
    magic, ver, lw, lh, w, h, enc, sz = struct.unpack_from("<4s7I", kimg)
    with Image.open(io.BytesIO(kimg[32 : 32 + sz])) as im:
        plate = im.convert("RGBA").crop((0, 88, w, 264))
    plate.paste((0, 0, 0, 0), (0, 88, w, 176))
    draw = ImageDraw.Draw(plate)
    font = ImageFont.truetype(str(font_path), 44)
    draw.text((w // 2, 132), "中文（澄空）", font=font, fill=(255, 255, 255, 255), anchor="mm")
    buf = io.BytesIO()
    plate.save(buf, "PNG", compress_level=9)
    payload = buf.getvalue()
    return struct.pack("<4s7I", b"KIMG", 1, lw, 176, w, 176, 7, len(payload)) + payload


def _slim_sysmes(data: bytes) -> bytes:
    langs, count = struct.unpack_from("<II", data)
    assert langs == 4
    rows = []
    for lang in range(langs):
        tbl = struct.unpack_from("<Q", data, 16 + 8 * lang)[0]
        r = []
        for i in range(count):
            off = struct.unpack_from("<Q", data, tbl + 8 * i)[0]
            r.append(data[off : data.index(0, off)])
        rows.append(r)
    out = bytearray(data[:16] + bytes(2 * 8 + 2 * count * 8))
    struct.pack_into("<I", out, 0, 2)
    for slot, lang in enumerate((1, 2)):
        tbl = 16 + 2 * 8 + slot * count * 8
        struct.pack_into("<Q", out, 16 + slot * 8, tbl)
        for i, val in enumerate(rows[lang]):
            struct.pack_into("<Q", out, tbl + 8 * i, len(out))
            out.extend(val + b"\0")
    return bytes(out)


def build_allui_from_switch(romfs: Path, mod_dir: Path, staging: Path) -> list[dict]:
    """Build V2 allui (KATL v2 + NXZ4 + KREF + KHD2) and ui-aliases.tsv directly from Switch+MOD."""
    t0 = time.time()
    print("[3/7] Building V2 allui (KATL v2 + NXZ4 + KREF) from Switch+MOD ...", flush=True)
    # Use romfs allui.hed/allui.nam with MOD allui.mrg
    hed_bytes = (romfs / "allui.hed").read_bytes()
    nam_bytes = (romfs / "allui.nam").read_bytes()
    mrg_path = mod_dir / "allui.mrg"
    font_path = mod_dir / "zc/arshanghaisonggbpro_lt.otf"

    rows = []
    for s, c, d in struct.iter_unpack("<IHH", hed_bytes):
        if s == 0xFFFFFFFF:
            break
        rows.append((s, c, d))
    names = [nam_bytes[i * 32 : (i + 1) * 32].split(b"\0", 1)[0].split(b"\r", 1)[0].decode("ascii", "replace")
             for i in range(len(rows))]

    aliases: list[tuple[str, str]] = []
    new_names: list[str] = []
    # raw_entries[i] = ('empty',) | ('katl', [(tname, kimg_bytes)]) | ('raw', bytes)
    raw_entries: list[tuple] = []
    title_gxt: bytes | None = None

    with mrg_path.open("rb") as mf:
        for i, (s, c, _) in enumerate(rows):
            nm = names[i]
            if c == 0 or nm == "NOFILE.EXISTS":
                new_names.append("NOFILE.EXISTS")
                raw_entries.append(("empty",))
                continue
            mf.seek(s * 2048)
            raw = unpack_nx_simple(mf.read(c * 2048))
            if re.search(r"_JA\.NXZ$", nm):
                if raw[:4] == b"BNTX":
                    for _, tname, _, _ in decode_bntx_textures(raw):
                        aliases.append((nm[:-7], tname))
            if re.search(r"_(JA|ZT|KO)\.NXZ$", nm):
                new_names.append("NOFILE.EXISTS")
                raw_entries.append(("empty",))
                continue

            new_names.append(nm)
            if raw[:4] == b"BNTX":
                members = []
                for k, tname, im, fmt in decode_bntx_textures(raw):
                    if i in (31, 32) and k == 0:
                        if title_gxt is None:
                            resized = c_resize_lanczos3(im, (960, 540))
                            title_gxt, _, _ = c_encode_kimg_gxt(resized, im.size)
                        members.append((tname, title_gxt))
                    else:
                        kimg = encode_portable_kimg(
                            im, im.size,
                            srgb=fmt not in ("0x201", "0x1d01", "0x2001", "0x1a01", "0x1c01"),
                            force_png=True,
                        )
                        if (i == 49 and k in (170, 247, 256, 260)) or (i == 65 and k in range(128, 134)):
                            kimg = _slim_4strip_kimg(kimg)
                        elif i in (1, 2) and k == 21:
                            kimg = _make_language_plate_kimg(kimg, font_path)
                        members.append((tname, kimg))
                raw_entries.append(("katl", members))
            elif i == 67:
                raw_entries.append(("raw", _slim_sysmes(raw)))
            elif i == 68:
                cnt = struct.unpack_from("<H", raw)[0]
                raw_entries.append(("raw", raw[:8] + raw[8 + cnt * 8 : 8 + cnt * 24]))
            else:
                raw_entries.append(("raw", raw))

    (staging / "ui-aliases.tsv").write_text("".join(f"{a}\t{n}\n" for a, n in aliases), encoding="utf-8")

    # Pack into V2 KATL v2 (inline sequential [nlen, plen, name, payload]) + NXZ4 LZ4-9
    # + KREF dedup + 2048-byte sector hed (identical layout to build_v2_assets.build_allui)
    n = len(rows)
    hed = bytearray()
    nam_out = bytearray()
    atlas_meta = []
    seen_members: dict[bytes, tuple[int, int, int]] = {}
    kref_count = 0
    sector = 0

    with (staging / "allui.mrg").open("wb") as out:
        for i in range(n):
            nm = new_names[i]
            nb = nm.encode("ascii")[:30]
            nam_out.extend(nb + b"\r\n" + bytes(30 - len(nb)))
            entry = raw_entries[i]
            if entry[0] == "empty":
                hed.extend(struct.pack("<IHH", 0, 0, 0))
                continue

            if entry[0] == "katl":
                members = entry[1]
                hashes = []
                uniq_batch = {}
                for tname, kimg in members:
                    h = hashlib.sha256(kimg).digest()
                    hashes.append(h)
                    if h not in seen_members and h not in uniq_batch:
                        uniq_batch[h] = kimg

                def _comp_one(kv):
                    h, img = kv
                    c = v2b.c_compress_nx(img, 1, 9, 0)
                    return h, (c if len(c) < len(img) else img)

                with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                    comp_map = dict(pool.map(_comp_one, uniq_batch.items()))

                katl = bytearray(struct.pack("<4sII", b"KATL", 2, len(members)))
                members_meta = []
                for (tname, kimg), h in zip(members, hashes):
                    m_info = v2b.parse_kimg_meta(kimg)
                    mb = tname.encode("utf-8")
                    if h in seen_members:
                        ref_idx, ref_off, ref_len = seen_members[h]
                        payload = struct.pack("<4sIII", b"KREF", ref_idx, ref_off, ref_len)
                        kref_count += 1
                    else:
                        payload = comp_map[h]
                    katl.extend(struct.pack("<II", len(mb), len(payload)))
                    katl.extend(mb)
                    mem_off = len(katl)
                    katl.extend(payload)
                    if h not in seen_members:
                        seen_members[h] = (i, mem_off, len(payload))
                    members_meta.append((tname, mem_off, len(payload), *m_info))

                pad = (-len(katl)) & 2047
                if pad:
                    katl.extend(bytes(pad))
                s_cnt = len(katl) // 2048
                hed.extend(struct.pack("<IHH", sector, s_cnt, s_cnt))
                out.write(katl)
                atlas_meta.append((i, nm, sector * 2048, s_cnt, s_cnt, len(katl), True, members_meta))
                sector += s_cnt
            else:
                raw = entry[1]
                c = v2b.c_compress_nx(raw, 1, 9, 0)
                stored_blob = c if len(c) < len(raw) else raw
                unp_s = (len(raw) + 2047) // 2048
                pad = (-len(stored_blob)) & 2047
                if pad:
                    stored_blob += bytes(pad)
                s_cnt = len(stored_blob) // 2048
                hed.extend(struct.pack("<IHH", sector, s_cnt, unp_s))
                out.write(stored_blob)
                sector += s_cnt
        hed.extend(b"\xff" * 8)

    (staging / "allui.hed").write_bytes(hed)
    (staging / "allui.nam").write_bytes(nam_out)
    sz = (staging / "allui.mrg").stat().st_size
    print(f"  allui built in {time.time()-t0:.1f}s: {sz/1048576:.2f} MiB (KREF dedup={kref_count})", flush=True)
    return atlas_meta


def build_savethumb_from_switch(romfs: Path, source_contract: dict, staging: Path):
    """Build V2 savethumb (KHD2 + grade=00 10,870 thumbnails + NXZ4 LZ4-9) directly from Switch."""
    t0 = time.time()
    print("[4/7] Building V2 savethumb (grade=00 NXZ4) from Switch RomFS ...", flush=True)
    readers = {b: SwitchArchive(romfs, b) for b in ("jallpac", "jallpachd", "allpacml", "allpachdml")}
    jp = readers["jallpac"]
    thumbs_by_stem: dict[str, int] = {}
    for i in range(jp.thumb_start + 1, len(jp.rows)):
        thumbs_by_stem.setdefault(jp.names[i].rsplit(".", 1)[0], i)

    g0_previews = [p for p in source_contract["previews"] if p["name"][1:3] == "00"]

    # Cache black 128x72 BC1 and transparent 2x2 BC3 stubs
    stub_black, _, _ = c_encode_kimg_gxt(Image.new("RGBA", (128, 72), (0, 0, 0, 255)), (320, 180), force_bc3=False)
    stub_black_nx = v2b.c_compress_nx(stub_black, 1, 9, 0)
    stub_trans, _, _ = c_encode_kimg_gxt(Image.new("RGBA", (2, 2), (0, 0, 0, 0)), (4, 4), force_bc3=True)
    stub_trans_nx = v2b.c_compress_nx(stub_trans, 1, 9, 0)

    def build_one(rec: dict) -> tuple[str, bytes, int]:
        nm = rec["name"]
        stem = nm.rsplit(".", 1)[0]
        if "private_sha256" in rec:
            if rec["physical"] == [128, 72]:
                return nm, stub_black_nx, len(stub_black)
            return nm, stub_trans_nx, len(stub_trans)
        src_stem = stem[3:]
        if src_stem in thumbs_by_stem:
            im, _ = jp.read_single_image(thumbs_by_stem[src_stem])
        else:
            found = None
            for b in ("allpachdml", "jallpachd", "allpacml", "jallpac"):
                if src_stem in readers[b].by_stem:
                    found = (b, readers[b].by_stem[src_stem])
                    break
            if found is None:
                return nm, stub_black_nx, len(stub_black)
            im, _ = readers[found[0]].read_single_image(found[1])
        im = c_resize_lanczos3(im, tuple(rec["physical"]))
        if stem[0] == "O":
            im.putalpha(255)
        kimg, _, _ = c_encode_kimg_gxt(im, tuple(rec["logical"]), force_bc3=(rec["format"] == 0x87000000))
        comp = v2b.c_compress_nx(kimg, 1, 9, 0)
        return nm, (comp if len(comp) < len(kimg) else kimg), len(kimg)

    n = len(g0_previews)
    hed = bytearray(struct.pack("<4sI", b"KHD2", n))
    nam = bytearray()
    mrg = bytearray()
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for nm, payload, unp_len in pool.map(build_one, g0_previews):
            pad = (-len(mrg)) & 15
            if pad:
                mrg.extend(bytes(pad))
            off16 = len(mrg) // 16
            mrg.extend(payload)
            hed.extend(struct.pack("<III", off16, len(payload), unp_len))
            nb = nm.encode("ascii")[:30]
            nam.extend(nb + b"\r\n" + bytes(30 - len(nb)))
            done += 1
            if done % 3000 == 0 or done == n:
                print(f"  savethumb: {done}/{n}", flush=True)

    for r in readers.values():
        r.close()
    (staging / "savethumb.hed").write_bytes(hed)
    (staging / "savethumb.nam").write_bytes(nam)
    (staging / "savethumb.mrg").write_bytes(mrg)
    print(f"  savethumb built in {time.time()-t0:.1f}s: {len(mrg)/1048576:.2f} MiB ({n} grade=00 entries)", flush=True)


def build_story_from_switch(
    readers: dict[str, SwitchArchive],
    recipe_arch: dict,
    name: str,
    aid: int,
    strip_names: frozenset[str],
    cgtab_names: set[str],
    staging: Path,
    kcov_out: list,
    jallpac_gxt_map: dict[bytes, int] | None = None,
    record_gxt_map: dict[bytes, int] | None = None,
):
    """Build 100% native 540p pure-DXT V2 story archive directly from Switch RomFS (0 PVRTC2, 1-Base)."""
    t0 = time.time()
    print(f"[5/7] Building {name} directly from Switch RomFS (100% 540p pure BC1/BC3, 1-Base) ...", flush=True)
    sw = readers[name]
    hd_name = {"jallpac": "jallpachd", "allpacml": "allpachdml"}.get(name, name)
    hd_sw = readers[hd_name]
    jp_stems = set(readers["jallpac"].by_stem.keys())

    originals = recipe_arch["originals"]
    variants = recipe_arch["variants"]
    n_orig = len(originals)

    # Filter to IDENTITY (grade=0, bright=1.0, contrast=1.0) variants; synthesize IDENTITY for any only-graded slot
    g0_set = {(v["source_index"], v["language"]) for v in variants
              if v["grade"] == 0 and v["bright_bits"] == "3F800000" and v["contrast_bits"] == "3F800000"}
    kept_variants: list[dict] = []
    seen_sl: set[tuple[int, int]] = set()
    for v in variants:
        sl = (v["source_index"], v["language"])
        is_id = (v["grade"] == 0 and v["bright_bits"] == "3F800000" and v["contrast_bits"] == "3F800000")
        if is_id:
            if sl not in seen_sl:
                kept_variants.append(v)
                seen_sl.add(sl)
        elif sl not in g0_set and sl not in seen_sl:
            # Synthesize IDENTITY variant so V2 GPU 1D LUT grades it dynamically
            synth = dict(v)
            synth["grade"] = 0
            synth["bright_bits"] = "3F800000"
            synth["contrast_bits"] = "3F800000"
            synth["name"] = f"KQ{v['source_index']:05X}00{v['language']:X}3F8000003F800000.NXZ"
            kept_variants.append(synth)
            seen_sl.add(sl)

    # jallpachd pruning: keep only CG Gallery (1,306 CGs in cgtab.rs) + jallpachd-exclusive entries
    if name == "jallpachd":
        def keep_hd_stem(stem: str) -> bool:
            return (stem in cgtab_names) or (stem not in jp_stems)
        kept_variants = [v for v in kept_variants if keep_hd_stem(v["source_name"].rsplit(".", 1)[0])]

    orig_has_identity = {v["source_index"] for v in kept_variants}
    legacy_thumb_start = 11414 if name == "jallpac" else n_orig

    # Build slot plan for [0..n_orig)
    new_names: list[str] = []
    new_slots: list = []
    orig_jobs: list[tuple[int, dict]] = []
    for i, rec in enumerate(originals):
        nm = rec["name"]
        new_names.append(nm)
        stem = nm.rsplit(".", 1)[0]
        if i >= legacy_thumb_start or nm == "NOFILE.EXISTS":
            new_slots.append(("empty",))
        elif i in orig_has_identity:
            new_slots.append(("dummy",))
        elif name == "jallpachd" and i > 0 and "magic" not in rec and not ((stem in cgtab_names) or (stem not in jp_stems)):
            new_slots.append(("dummy",))
        elif "magic" in rec:
            new_slots.append(("raw", sw.read_raw(i)))
        else:
            new_slots.append(("orig_pending", stem))
            orig_jobs.append((i, rec))

    # Helper to decode Switch source image for a variant (preferring 1080p jallpachd when available!)
    def load_variant_source(v: dict) -> Image.Image:
        stem = v["source_name"].rsplit(".", 1)[0]
        is_thumb = v["source_index"] >= sw.thumb_start
        if not is_thumb and stem in hd_sw.by_stem:
            im, _ = hd_sw.read_single_image(hd_sw.by_stem[stem])
        else:
            sidx = v["source_index"] if is_thumb else sw.by_stem[stem]
            im, _ = sw.read_single_image(sidx)
        lang = v["language"]
        if lang:
            y0 = im.height * lang // 4
            im = im.crop((0, y0, im.width, y0 + im.height // 4))
        return im

    def build_orig_entry(job: tuple[int, dict]) -> tuple[int, bytes]:
        i, rec = job
        im, _ = sw.read_single_image(i)
        stem = rec["name"].rsplit(".", 1)[0]
        pw, ph = rec["physical"]
        if (name in ("allpacml", "allpachdml") or stem in strip_names) and im.height >= 4 and rec["logical"][1] * 2 == im.height:
            target = Image.new("RGBA", (pw, ph))
            for slot in (1, 2):
                y0 = im.height * slot // 4
                part = im.crop((0, y0, im.width, y0 + im.height // 4))
                target.paste(c_resize_lanczos3(part, (pw, ph // 2)), (0, (slot - 1) * (ph // 2)))
            im = target
        else:
            im = c_resize_lanczos3(im, (pw, ph))
        codec = rec["codec"]
        if codec == 9:
            kimg, _, _ = c_encode_kimg_gxt(im, tuple(rec["logical"]))
            return i, kimg
        elif codec == 1:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=90, subsampling=2, optimize=True, progressive=False)
            p = buf.getvalue()
            return i, struct.pack("<4s7I", b"KIMG", 1, *rec["logical"], im.width, im.height, 1, len(p)) + p
        else:
            buf = io.BytesIO()
            im.save(buf, "PNG", compress_level=9)
            p = buf.getvalue()
            return i, struct.pack("<4s7I", b"KIMG", 1, *rec["logical"], im.width, im.height, 7, len(p)) + p

    def build_variant_entry(v: dict):
        im = load_variant_source(v)
        pw, ph = v["physical"]
        lw, lh = v["logical"]
        ostem = v["source_name"].rsplit(".", 1)[0]
        if not v.get("tiled"):
            resized = c_resize_lanczos3(im, (pw, ph))
            kimg, _, _ = c_encode_kimg_gxt(resized, (lw, lh))
            return v, ostem, False, kimg, None
        # Tiled KQTL: low-mem fallback + 504x504 (+4px guard) tiles
        fb_pw, fb_ph = v["fallback"]["physical"]
        fb_lw, fb_lh = v["fallback"]["logical"]
        fb_im = c_resize_lanczos3(im, (fb_pw, fb_ph))
        fb_kimg, fb_fmt, fb_pay = c_encode_kimg_gxt(fb_im, (fb_lw, fb_lh))
        full = c_resize_lanczos3(im, (pw, ph))
        tiles = [(fb_kimg, fb_pw, fb_ph, fb_fmt, fb_pay)]
        for y in range(0, ph, 504):
            for x in range(0, pw, 504):
                crop = full.crop((max(0, x - 4), max(0, y - 4), min(pw, x + 508), min(ph, y + 508)))
                tkimg, tfmt, tpay = c_encode_kimg_gxt(crop, crop.size)
                tiles.append((tkimg, crop.width, crop.height, tfmt, tpay))
        return v, ostem, True, None, tiles

    unpacked_map: dict[int, bytes] = {}
    gxt_meta: dict[int, tuple] = {}
    non_gxt_indices: list[int] = []

    def register_unpacked(idx: int, stem: str, tile_slot: int, data: bytes):
        unpacked_map[idx] = data
        gi = v2b.gxt_info(data)
        if gi is not None:
            mode, hdr_len, nblocks, bsz, gfmt, pw, ph = gi
            gxt_meta[idx] = (stem, tile_slot, mode, hdr_len, nblocks, bsz, pw, ph, gfmt)
        else:
            non_gxt_indices.append(idx)

    # Encode ORIG_NO_KQ entries in parallel
    print(f"  {name}: encoding {len(orig_jobs)} ORIG_NO_KQ + {len(kept_variants)} 1-Base variants ...", flush=True)
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for idx, data in pool.map(build_orig_entry, orig_jobs):
            stem = new_slots[idx][1]
            new_slots[idx] = ("encoded",)
            register_unpacked(idx, stem, -1, data)

    # Encode 1-Base variants in parallel (bounded chunks to keep RAM modest)
    kred_count = 0
    done_v = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for start in range(0, len(kept_variants), MAX_WORKERS * 8):
            batch = kept_variants[start : start + MAX_WORKERS * 8]
            for v, ostem, is_tiled, single_kimg, tiles in pool.map(build_variant_entry, batch):
                done_v += 1
                if done_v % 1000 == 0 or done_v == len(kept_variants):
                    print(f"  {name}: encoded {done_v}/{len(kept_variants)} variants", flush=True)
                kq_idx = len(new_names)
                lw, lh = v["logical"]
                if not is_tiled:
                    assert single_kimg is not None
                    gxt_hash = hashlib.sha256(single_kimg[32:]).digest()
                    if jallpac_gxt_map is not None and gxt_hash in jallpac_gxt_map:
                        kred = struct.pack("<4sIII", b"KRED", jallpac_gxt_map[gxt_hash], lw, lh)
                        new_names.append(v["name"])
                        new_slots.append(("kred", kred))
                        kred_count += 1
                    else:
                        if record_gxt_map is not None:
                            record_gxt_map.setdefault(gxt_hash, kq_idx)
                        new_names.append(v["name"])
                        new_slots.append(("encoded",))
                        register_unpacked(kq_idx, ostem, 0, single_kimg)
                else:
                    assert tiles is not None
                    pw, ph = v["physical"]
                    cols, rows_cnt = math.ceil(pw / 504), math.ceil(ph / 504)
                    # Check KRED redirect for tiled CGs
                    thash = hashlib.sha256()
                    for tkimg, *_ in tiles:
                        thash.update(tkimg[32:])
                    tdig = thash.digest()
                    if jallpac_gxt_map is not None and tdig in jallpac_gxt_map:
                        kred = struct.pack("<4sIII", b"KRED", jallpac_gxt_map[tdig], lw, lh)
                        new_names.append(v["name"])
                        new_slots.append(("kred", kred))
                        kred_count += 1
                    else:
                        if record_gxt_map is not None:
                            record_gxt_map.setdefault(tdig, kq_idx)
                        kqtl = bytearray(struct.pack("<4s7I", b"KQTL", 1, lw, lh, pw, ph, cols, rows_cnt))
                        for slot_i, (_, tw, th, tfmt, tpay) in enumerate(tiles):
                            kqtl.extend(struct.pack("<5I", kq_idx + 1 + slot_i, tw, th, tfmt, tpay))
                        new_names.append(v["name"])
                        new_slots.append(("kqtl", bytes(kqtl)))
                        for slot_i, (tkimg, *_) in enumerate(tiles):
                            tidx = len(new_names)
                            new_names.append(f"KQT{kq_idx:07X}{slot_i:03X}.NXZ")
                            new_slots.append(("encoded",))
                            register_unpacked(tidx, ostem, slot_i, tkimg)

    # Append KQ_VARIANTS.NXZ marker
    new_names.append("KQ_VARIANTS.NXZ")
    new_slots.append(("raw", b"KQ_VARIANTS_V2\0\0"))
    print(f"  {name}: entries={len(new_names)}, GXT={len(gxt_meta)}, KRED={kred_count}", flush=True)

    # KCOV analysis in parallel
    def run_kcov(idx: int):
        res = v2b.c_kcov_analyze(unpacked_map[idx])
        return (idx, res) if res is not None else None

    kcov_hits = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for res in pool.map(run_kcov, list(gxt_meta.keys())):
            if res is not None:
                idx, (pw, ph, kind, opq, rects) = res
                kcov_out.append((aid, idx, pw, ph, kind, opq, rects))
                kcov_hits += 1
    print(f"  {name}: KCOV analyzed {kcov_hits}/{len(gxt_meta)} textures", flush=True)

    # KDP1 MST planning (identical algorithm to build_v2_assets.py)
    families: dict[tuple, list[int]] = defaultdict(list)
    for idx, (ostem, tslot, mode, hdr_len, nblocks, bsz, pw, ph, gfmt) in gxt_meta.items():
        if nblocks >= 64:
            families[(v2b.family_key(ostem), tslot, pw, ph, mode, nblocks)].append(idx)

    parent_of: dict[int, int | None] = {}
    kdp1_children = 0

    def plan_family(members: list[int]):
        if len(members) <= 1:
            return [(m, None) for m in members]
        if len(members) > 48:
            root = members[0]
            _, _, _, hdr_len, nblocks, bsz, *_ = gxt_meta[root]
            res = [(root, None)]
            for m in members[1:]:
                diff = v2b.c_kdp1_diff_count(unpacked_map[root], unpacked_map[m], hdr_len, nblocks, bsz)
                res.append((m, root if diff * 100 < nblocks * 78 else None))
            return res
        k = len(members)
        _, _, _, hdr_len, nblocks, bsz, *_ = gxt_meta[members[0]]
        dist = [[0] * k for _ in range(k)]
        for a in range(k):
            for b in range(a + 1, k):
                d = v2b.c_kdp1_diff_count(unpacked_map[members[a]], unpacked_map[members[b]], hdr_len, nblocks, bsz)
                dist[a][b] = d
                dist[b][a] = d
        root = min(range(k), key=lambda a: sum(dist[a]))
        in_tree = [False] * k
        in_tree[root] = True
        best_p = [root] * k
        best_d = [dist[root][i] for i in range(k)]
        depth = [0] * k
        res = [(members[root], None)]
        for _ in range(k - 1):
            u = min((i for i in range(k) if not in_tree[i]), key=lambda i: best_d[i])
            in_tree[u] = True
            p = best_p[u]
            if best_d[u] * 100 < nblocks * 78 and depth[p] < 2:
                depth[u] = depth[p] + 1
                res.append((members[u], members[p]))
            else:
                depth[u] = 0
                res.append((members[u], None))
            for v_i in range(k):
                if not in_tree[v_i] and depth[u] < 2 and dist[u][v_i] < best_d[v_i]:
                    best_d[v_i] = dist[u][v_i]
                    best_p[v_i] = u
        return res

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for fplan in pool.map(plan_family, list(families.values())):
            for m, p in fplan:
                parent_of[m] = p
                if p is not None:
                    kdp1_children += 1

    # Compress all GXT + non-GXT entries
    encoded_payloads: dict[int, tuple[bytes, int]] = {}
    def compress_gxt(idx: int):
        data = unpacked_map[idx]
        ostem, _, mode, hdr_len, *_ = gxt_meta[idx]
        p = parent_of.get(idx)
        if p is not None:
            patch, _ = v2b.c_kdp1_build(unpacked_map[p], data, p, mode, hdr_len)
            comp = v2b.c_compress_nx(patch, 1 if v2b.is_hot_character(ostem) else 2,
                                     9 if v2b.is_hot_character(ostem) else 19, 0)
            if len(comp) < len(data):
                return idx, comp, len(data)
        comp = v2b.c_compress_nx(data, 2, 19, mode)
        return idx, (comp if len(comp) < len(data) else data), len(data)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for idx, comp, unp in pool.map(compress_gxt, list(gxt_meta.keys())):
            encoded_payloads[idx] = (comp, unp)
    for idx in list(gxt_meta.keys()):
        del unpacked_map[idx]

    def compress_nongxt(idx: int):
        data = unpacked_map[idx]
        if len(data) > 128:
            comp = v2b.c_compress_nx(data, 2, 19, 0)
            if len(comp) + 64 < len(data):
                return idx, comp, len(data)
        return idx, data, len(data)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for idx, comp, unp in pool.map(compress_nongxt, non_gxt_indices):
            encoded_payloads[idx] = (comp, unp)
    unpacked_map.clear()

    # Write KHD2 + NAM + 1 GiB split MRG volumes (parent-child locality ordering)
    n_new = len(new_names)
    hed = bytearray(struct.pack("<4sI", b"KHD2", n_new))
    hed.extend(bytes(n_new * 12))
    nam = bytearray()
    for nm in new_names:
        nb = nm.encode("ascii")[:30]
        nam.extend(nb + b"\r\n" + bytes(30 - len(nb)))

    children_of: dict[int, list[int]] = defaultdict(list)
    for idx, p in parent_of.items():
        if p is not None:
            children_of[p].append(idx)
    visited: set[int] = set()
    write_order: list[int] = []
    for idx in range(n_new):
        if idx in visited or parent_of.get(idx) is not None:
            continue
        write_order.append(idx)
        visited.add(idx)
        for ch in children_of.get(idx, ()):
            if ch not in visited:
                write_order.append(ch)
                visited.add(ch)
                for gch in children_of.get(ch, ()):
                    if gch not in visited:
                        write_order.append(gch)
                        visited.add(gch)
    for idx in range(n_new):
        if idx not in visited:
            write_order.append(idx)

    vol_idx, vol_pos, total_pos = 0, 0, 0
    vol_files: list[Path] = []
    def open_vol(vi):
        vp = staging / (f"{name}.mrg" if vi == 0 else f"{name}.mrg.{vi:03d}")
        vol_files.append(vp)
        return vp.open("wb")
    out = open_vol(0)

    def write_bytes(buf: bytes):
        nonlocal vol_idx, vol_pos, total_pos, out
        mv = memoryview(buf)
        while len(mv):
            avail = v2b.VOL_BYTES - vol_pos
            if avail == 0:
                out.close()
                vol_idx += 1
                vol_pos = 0
                out = open_vol(vol_idx)
                avail = v2b.VOL_BYTES
            take = min(len(mv), avail)
            out.write(mv[:take])
            mv = mv[take:]
            vol_pos += take
            total_pos += take

    write_bytes(b"DUMMY\0\0\0\0\0\0\0\0\0\0\0")
    for idx in write_order:
        slot = new_slots[idx]
        tag = slot[0]
        if tag == "empty":
            struct.pack_into("<III", hed, 8 + idx * 12, 0, 0, 0)
            continue
        if tag == "dummy":
            struct.pack_into("<III", hed, 8 + idx * 12, 0, 16, 16)
            continue
        if tag in ("kred", "kqtl", "raw"):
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
    (staging / f"{name}.hed").write_bytes(hed)
    (staging / f"{name}.nam").write_bytes(nam)
    print(f"  {name} built in {time.time()-t0:.1f}s: {total_pos/1048576:.2f} MiB "
          f"({len(vol_files)} vols; kdp1_children={kdp1_children}, kred={kred_count})", flush=True)


def build_japanese_addon(romfs: Path, manifest_sha: str, out_root: Path):
    """Build language-ja.mrg + language-ja-ui/ directly from un-modded Switch RomFS."""
    t0 = time.time()
    print("[7/7] Building Japanese add-on (language-ja.mrg + language-ja-ui/) ...", flush=True)
    orig_blocks = unpack_mzp((romfs / "script_text.mrg").read_bytes())
    assert len(orig_blocks) == 10
    ja_offsets, ja_text = orig_blocks[0], orig_blocks[1]
    ja_font = (romfs / "ja/FOT-MatissePro-B.otf").read_bytes()
    assert ja_font.startswith(b"OTTO")
    ja_mrg = out_root / "language-ja.mrg"
    with ja_mrg.open("wb") as f:
        f.write(struct.pack("<8s64s3I", b"KNIFEJA1", manifest_sha.encode("ascii"),
                            len(ja_offsets), len(ja_text), len(ja_font)))
        f.write(ja_offsets)
        f.write(ja_text)
        f.write(ja_font)

    # Japanese UI archive (allui_ja.hed/nam/mrg)
    ui_sw = SwitchArchive(romfs, "allui")
    members: list[tuple[str, bytes]] = []
    for i, nm in enumerate(ui_sw.names):
        if nm.upper().endswith("_JA.NXZ"):
            raw = unpack_nx_simple(ui_sw.read_raw(i))
            if raw[:4] != b"BNTX":
                continue
            rows = []
            for _, tname, im, _ in decode_bntx_textures(raw):
                lw, lh = im.size
                sw, sh = max(1, math.floor(lw * 0.5 + 0.5)), max(1, math.floor(lh * 0.5 + 0.5))
                if sw > ALTERED_ATLAS_BOUNDS[0] or sh > ALTERED_ATLAS_BOUNDS[1]:
                    fac = min(ALTERED_ATLAS_BOUNDS[0] / sw, ALTERED_ATLAS_BOUNDS[1] / sh)
                    sw, sh = max(1, round(sw * fac)), max(1, round(sh * fac))
                resized = c_resize_lanczos3(im, (sw, sh))
                buf = io.BytesIO()
                resized.save(buf, "PNG", compress_level=6)
                png = buf.getvalue()
                kimg = struct.pack("<4s7I", b"KIMG", 1, lw, lh, sw, sh, 7, len(png)) + png
                rows.append((tname, kimg))
            katl = bytearray(struct.pack("<4s2I", b"KATL", 1, len(rows)))
            for tname, kimg in rows:
                tb = tname.encode("utf-8")
                katl.extend(struct.pack("<2I", len(tb), len(kimg)) + tb + kimg)
            members.append((nm, bytes(katl)))
    members.sort(key=lambda x: x[0])
    # Append SYSMES_TEXT.DAT (67) and CONTHELP_TXT_UV.BIN (68)
    members.append(("SYSMES_TEXT.DAT", unpack_nx_simple(ui_sw.read_raw(67))))
    members.append(("CONTHELP_TXT_UV.BIN", unpack_nx_simple(ui_sw.read_raw(68))))
    ui_sw.close()

    ja_ui_dir = out_root / "language-ja-ui"
    if ja_ui_dir.exists():
        shutil.rmtree(ja_ui_dir)
    ja_ui_dir.mkdir(parents=True, exist_ok=True)
    with (ja_ui_dir / "allui_ja.mrg").open("wb") as mrg, \
         (ja_ui_dir / "allui_ja.hed").open("wb") as hed, \
         (ja_ui_dir / "allui_ja.nam").open("wb") as nam:
        for nm, data in members:
            secs = (len(data) + 2047) // 2048
            hed.write(struct.pack("<I2H", mrg.tell() // 2048, secs, secs))
            nam.write(struct.pack("<30s2s", nm.encode("ascii"), b"\r\n"))
            mrg.write(data)
            mrg.write(bytes(secs * 2048 - len(data)))
        hed.write(b"\xff" * 8)
    print(f"  Japanese add-on ready in {time.time()-t0:.1f}s: language-ja.mrg ({ja_mrg.stat().st_size/1048576:.2f} MiB) + language-ja-ui/", flush=True)


# ==============================================================================
# 4. CLI & Main Orchestrator
# ==============================================================================

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="One-shot builder: Switch Original NSP (v0 + 1.02 + Chengkong MOD) -> V2 Balanced PSV-Speed Pack."
    )
    src = ap.add_argument_group("Switch game inputs (use either --base/--update/--keys OR --romfs)")
    src.add_argument("--base", type=Path, help="Switch BASE NSP (010012A017F18000, v0)")
    src.add_argument("--update", type=Path, help="Switch 1.02 UPDATE NSP (010012A017F18800, v131072)")
    src.add_argument("--keys", type=Path, help="Path to Switch prod.keys")
    src.add_argument("--romfs", type=Path, help="Already-extracted merged Switch RomFS directory (skips NSP extraction)")
    src.add_argument("--extractor", type=str, default=None, help="Path to nstool or hactool binary")

    ap.add_argument("--mod", type=Path, required=True,
                    help="Chengkong translation MOD (extracted 010012A017F18000/romfs/ dir OR .rar/.zip archive)")
    fnt = ap.add_argument_group("Switch shared fonts (use either --fonts-dir OR --firmware)")
    fnt.add_argument("--fonts-dir", type=Path, help="Directory containing the 3 Switch shared .bfttf fonts")
    fnt.add_argument("--firmware", type=Path, help="Switch firmware registered/ NCA directory")

    ap.add_argument("--out-root", type=Path, required=True,
                    help="Output V2 WitchontheHolyNight/ directory")
    ap.add_argument("--work-dir", type=Path, default=None,
                    help="Working/cache directory (default: <out-root>/.v2_switch_work)")
    ap.add_argument("--keep-work", action="store_true",
                    help="Keep extracted RomFS and audio/movie caches in --work-dir for fast re-runs")
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO,
                    help="mofa-vita repository root")
    ap.add_argument("--no-sync-repo", action="store_true",
                    help="Do not overwrite knife/knife/data/vita* compiled bindings in --repo")
    ap.add_argument("--skip-ja", action="store_true",
                    help="Skip building optional language-ja.mrg and language-ja-ui/ add-on")
    ap.add_argument("--ffmpeg", type=str, default=shutil.which("ffmpeg") or "ffmpeg",
                    help="Path to ffmpeg binary")
    ap.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 8),
                    help="Parallel worker threads")
    ap.add_argument("--rebuild-lib", action="store_true", help="Force recompile libv2tool.c")
    return ap.parse_args()


def main():
    global lib, MAX_WORKERS, FFMPEG
    args = parse_args()
    t_all = time.time()

    repo = args.repo.resolve()
    out_root = args.out_root.resolve()
    work_dir = (args.work_dir or (out_root / ".v2_switch_work")).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    staging = work_dir / "v2_staging"

    MAX_WORKERS = max(1, args.jobs)
    FFMPEG = args.ffmpeg
    lib = load_libv2tool(force_rebuild=args.rebuild_lib)
    v2b.lib = lib
    v2b.REPO = repo
    v2b.FFMPEG = FFMPEG
    v2b.MAX_WORKERS = MAX_WORKERS

    print("=== One-Shot Switch Original -> V2 Balanced PSV-Speed Asset Builder ===", flush=True)

    # Step 0: Resolve Switch RomFS, MOD, and 3 shared BFTTF fonts
    if args.romfs:
        romfs = args.romfs.resolve()
    else:
        if not (args.base and args.update and args.keys):
            raise SystemExit("Error: provide either --romfs OR all of --base, --update, --keys")
        romfs = extract_merged_romfs(args.base.resolve(), args.update.resolve(), args.keys.resolve(),
                                     work_dir, args.extractor)

    mod_dir = resolve_mod_dir(args.mod.resolve(), work_dir)
    fonts_dir = resolve_fonts(
        args.fonts_dir.resolve() if args.fonts_dir else None,
        args.firmware.resolve() if args.firmware else None,
        args.keys.resolve() if args.keys else None,
        work_dir,
        args.extractor,
    )

    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    sr = repo / "tools/source_replay"
    recipe = json.loads(gzip.open(sr / "recipe.json.gz").read())
    source_contract = json.loads(gzip.open(sr / "source-contract.json.gz").read())
    base_manifest = json.loads(gzip.open(sr / "manifest-100.json.gz").read())
    strip_names = load_strip_names(repo)
    cgtab_names = load_cgtab_names(repo)

    # Step 1: Direct files, scripts, fonts, parts, 540p movies
    build_direct_parts_and_movies(romfs, mod_dir, fonts_dir, repo, staging, work_dir)

    # Step 2: Audio banks (voice.mrg, bgm.mrg, se.mrg)
    stream_rows = build_audio_banks(romfs, source_contract, staging, work_dir)

    # Step 3: allui (KATL v2 + NXZ4 + KREF) + ui-aliases.tsv
    atlas_meta = build_allui_from_switch(romfs, mod_dir, staging)

    # Step 4: savethumb (grade=00 NXZ4)
    build_savethumb_from_switch(romfs, source_contract, staging)

    # Step 5: Story archives (100% 540p pure BC1/BC3, 1-Base, KDP1, KRED, KCOV)
    kcov_entries: list = []
    jallpac_gxt_map: dict[bytes, int] = {}
    readers = {b: SwitchArchive(romfs, b) for b in ("jallpac", "jallpachd", "allpacml", "allpachdml")}
    try:
        build_story_from_switch(readers, recipe["archives"]["jallpac"], "jallpac", 0,
                                strip_names, cgtab_names, staging, kcov_entries,
                                jallpac_gxt_map=None, record_gxt_map=jallpac_gxt_map)
        build_story_from_switch(readers, recipe["archives"]["jallpachd"], "jallpachd", 1,
                                strip_names, cgtab_names, staging, kcov_entries,
                                jallpac_gxt_map=jallpac_gxt_map, record_gxt_map=None)
        build_story_from_switch(readers, recipe["archives"]["allpacml"], "allpacml", 2,
                                strip_names, cgtab_names, staging, kcov_entries)
        build_story_from_switch(readers, recipe["archives"]["allpachdml"], "allpachdml", 3,
                                strip_names, cgtab_names, staging, kcov_entries)
    finally:
        for r in readers.values():
            r.close()

    # Step 6: kcov.bin, manifest, compiled bindings, 2-volume MOFAPAK1
    v2b.build_kcov_bin(kcov_entries, staging / "kcov.bin")
    base_manifest["files"] = stream_rows  # exact stream rows just built from Switch!
    manifest_sha = v2b.build_manifest_and_bindings(
        base_manifest, staging, atlas_meta, sync_repo=not args.no_sync_repo
    )
    out_root.mkdir(parents=True, exist_ok=True)
    pak_total = v2b.pack_mofapak(staging, out_root / "assets", manifest_sha)

    # Step 7: Optional Japanese add-on directly from un-modded Switch RomFS
    if not args.skip_ja:
        build_japanese_addon(romfs, manifest_sha, out_root)

    if not args.keep_work and work_dir.exists():
        shutil.rmtree(work_dir)
    elif staging.exists():
        shutil.rmtree(staging)

    if not args.no_sync_repo:
        subprocess.run(
            [sys.executable, str(repo / "vita_asset_pipeline/build_binding.py"),
             "--project", str(repo), "--assets", str(out_root / "assets"), "--check"],
            check=True,
        )

    print(f"\n=== ALL DONE in {time.time()-t_all:.1f}s ===", flush=True)
    print(f"V2 Balanced Output : {out_root}", flush=True)
    print(f"Total MOFAPAK1     : {pak_total/1048576:.2f} MiB ({pak_total/1e9:.3f} GB)", flush=True)
    print(f"Manifest SHA-256   : {manifest_sha}", flush=True)


if __name__ == "__main__":
    main()
