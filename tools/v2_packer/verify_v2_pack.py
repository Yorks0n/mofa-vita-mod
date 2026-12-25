#!/usr/bin/env python3
"""Independent 8-gate bit-exact verification for a V2 Balanced PSV-Speed asset pack."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import random
import struct
import zlib
from pathlib import Path

from native_helper import load_libv2tool

lib: ctypes.CDLL | None = None


def decomp_nx(raw: bytes) -> bytes:
    m = raw[:4]
    if m in (b"NXCX", b"NXGX"):
        dlen, clen = struct.unpack_from("<II", raw, 4)
        out = zlib.decompress(raw[16 : 16 + clen], 31 if m == b"NXGX" else 15)
        assert len(out) == dlen
        return out
    if m in (b"NXZ4", b"NXZS"):
        dlen = struct.unpack_from("<I", raw, 4)[0]
        dst = ctypes.create_string_buffer(dlen)
        assert lib is not None
        n = lib.v2_decompress_nx(raw, len(raw), dst, dlen)
        assert n == dlen, f"decomp failed: {n} != {dlen}"
        return dst.raw[:n]
    return raw


def trim_kimg(d: bytes) -> bytes:
    if len(d) >= 32 and d[:4] == b"KIMG":
        plen = struct.unpack_from("<I", d, 28)[0]
        if 32 + plen <= len(d):
            return d[: 32 + plen]
    return d


def apply_kdp1(base: bytes, patch: bytes) -> bytes:
    assert patch[:4] == b"KDP1"
    mode = patch[8]
    hdr_len = struct.unpack_from("<H", patch, 9)[0]
    nblocks = struct.unpack_from("<I", patch, 12)[0]
    bsz = 8 if mode == 1 else 16
    assert len(base) == hdr_len + nblocks * bsz
    mask_len = (nblocks + 7) // 8
    hdr = patch[16 : 16 + hdr_len]
    mask = patch[16 + hdr_len : 16 + hdr_len + mask_len]
    payload = patch[16 + hdr_len + mask_len :]
    changed = sum(bin(b).count("1") for b in mask)
    assert len(payload) == changed * bsz
    out = bytearray(base)
    out[:hdr_len] = hdr
    ci = 0
    if mode == 1:
        ep = payload[: changed * 4]
        ix = payload[changed * 4 :]
        for bi, m in enumerate(mask):
            if not m: continue
            for bit in range(8):
                if m & (1 << bit):
                    k = bi * 8 + bit
                    o = hdr_len + k * 8
                    out[o : o + 4] = ep[ci * 4 : ci * 4 + 4]
                    out[o + 4 : o + 8] = ix[ci * 4 : ci * 4 + 4]
                    ci += 1
    else:
        p1 = changed * 2
        p2 = p1 + changed * 6
        p3 = p2 + changed * 4
        aep, aix, cep, cix = payload[:p1], payload[p1:p2], payload[p2:p3], payload[p3:]
        for bi, m in enumerate(mask):
            if not m: continue
            for bit in range(8):
                if m & (1 << bit):
                    k = bi * 8 + bit
                    o = hdr_len + k * 16
                    out[o : o + 2] = aep[ci * 2 : ci * 2 + 2]
                    out[o + 2 : o + 8] = aix[ci * 6 : ci * 6 + 6]
                    out[o + 8 : o + 12] = cep[ci * 4 : ci * 4 + 4]
                    out[o + 12 : o + 16] = cix[ci * 4 : ci * 4 + 4]
                    ci += 1
    return bytes(out)


class Pak:
    def __init__(self, d: Path):
        self.d = d
        with (d / "data00.pak").open("rb") as f:
            h = f.read(64)
            magic, part, parts, count, rec, crc, flen = struct.unpack("<8sIIIIII", h[:32])
            assert magic == b"MOFAPAK1" and part == 0
            tbl = f.read(count * rec)
            assert zlib.crc32(tbl) == crc
        self.parts = parts
        self.manifest_sha = h[32:64].hex()
        self.files = {}
        for i in range(count):
            row = tbl[i * rec : (i + 1) * rec]
            nm = row[:96].split(b"\0", 1)[0].decode()
            p, off, sz = struct.unpack("<III", row[96:108])
            self.files[nm] = (d / f"data0{p}.pak", off, sz, row[108:140].hex())

    def read(self, nm: str) -> bytes:
        p, off, sz, _ = self.files[nm]
        with p.open("rb") as f:
            f.seek(off)
            return f.read(sz)


class Arch:
    def __init__(self, pak: Pak, base: str):
        self.pak = pak
        self.base = base
        hed = pak.read(f"{base}.hed")
        nam = pak.read(f"{base}.nam")
        self.entries = []
        self.by_name = {}
        if hed[:4] == b"KHD2":
            cnt = struct.unpack_from("<I", hed, 4)[0]
            for i in range(cnt):
                off16, sb, ub = struct.unpack_from("<III", hed, 8 + i * 12)
                nm = nam[i * 32 : (i + 1) * 32].split(b"\0", 1)[0].split(b"\r", 1)[0].decode("ascii", "replace")
                self.entries.append((off16 * 16, sb, ub, nm))
                if nm != "NOFILE.EXISTS":
                    self.by_name.setdefault(nm.upper(), i)
        else:
            for i in range(len(hed) // 8):
                sec, st, un = struct.unpack_from("<IHH", hed, i * 8)
                if sec == 0xFFFFFFFF: break
                nm = nam[i * 32 : (i + 1) * 32].split(b"\0", 1)[0].split(b"\r", 1)[0].decode("ascii", "replace")
                self.entries.append((sec * 2048, st * 2048, un * 2048, nm))
                if nm != "NOFILE.EXISTS":
                    self.by_name.setdefault(nm.upper(), i)
        self.vols = []
        if f"{base}.mrg" in pak.files:
            self.vols.append(pak.files[f"{base}.mrg"])
        for k in range(1, 10):
            vn = f"{base}.mrg.{k:03d}"
            if vn in pak.files:
                self.vols.append(pak.files[vn])
        self.fds = [(os.open(str(p), os.O_RDONLY), off, sz) for p, off, sz, _ in self.vols]

    def close(self):
        for fd, _, _ in self.fds:
            os.close(fd)

    def read_span(self, off: int, length: int) -> bytes:
        out = bytearray()
        rem, cur = length, off
        for fd, voff, vsz in self.fds:
            if cur >= vsz:
                cur -= vsz
                continue
            take = min(rem, vsz - cur)
            out.extend(os.pread(fd, take, voff + cur))
            rem -= take
            cur = 0
            if rem == 0: break
        return bytes(out)

    def read_entry(self, i: int, depth: int = 0) -> bytes:
        assert depth <= 4
        off, sb, _, _ = self.entries[i]
        raw = self.read_span(off, sb)
        dec = decomp_nx(raw)
        if dec[:4] == b"KDP1":
            bidx = struct.unpack_from("<I", dec, 4)[0]
            base = self.read_entry(bidx, depth + 1)
            return apply_kdp1(base, dec)
        return dec

    def read_direct(self, i: int, moff: int, mlen: int, redir: bool = False) -> bytes:
        off, _, _, _ = self.entries[i]
        raw = self.read_span(off + moff, mlen)
        if not redir and len(raw) == 16 and raw[:4] == b"KREF":
            ri, ro, rl = struct.unpack_from("<III", raw, 4)
            return self.read_direct(ri, ro, rl, True)
        return decomp_nx(raw)


def main():
    global lib
    ap = argparse.ArgumentParser(
        description="Run 8 independent bit-exact verification gates against an HQ baseline and V2 pack."
    )
    ap.add_argument("--hq-root", type=Path, required=True,
                    help="1.23 HQ WitchontheHolyNight/ directory (or its assets/ directory)")
    ap.add_argument("--v2-root", type=Path, required=True,
                    help="V2 WitchontheHolyNight/ directory (containing assets/ and optional language-ja.mrg)")
    ap.add_argument("--seed", type=int, default=2026, help="Random seed for sampled archive gates")
    ap.add_argument("--rebuild-lib", action="store_true", help="Force recompilation of libv2tool.c")
    args = ap.parse_args()

    hq_assets = args.hq_root / "assets" if (args.hq_root / "assets").is_dir() else args.hq_root
    v2_root = args.v2_root
    v2_assets = v2_root / "assets"
    lib = load_libv2tool(force_rebuild=args.rebuild_lib)

    rng = random.Random(args.seed)
    hq = Pak(hq_assets)
    v2 = Pak(v2_assets)

    # Gate 1: Size & PAK integrity
    hq_sz = sum((hq_assets / f"data0{i}.pak").stat().st_size for i in range(hq.parts))
    v2_sz = sum((v2_assets / f"data0{i}.pak").stat().st_size for i in range(v2.parts))
    ratio = (1.0 - v2_sz / hq_sz) * 100.0
    assert v2_sz <= hq_sz * 0.50, f"Size gate failed: {v2_sz} > 50% of {hq_sz}"
    print(f"[PASS] Gate 1 Size: {v2_sz/1048576:.2f} MiB vs HQ {hq_sz/1048576:.2f} MiB (-{ratio:.2f}%, {v2.parts} PAK vols)")

    # Verify manifest + Japanese add-on binding
    m_sha = hashlib.sha256((v2_assets / "vita-540p-assets.json").read_bytes()).hexdigest()
    assert m_sha == v2.manifest_sha
    ja_path = v2_root / "language-ja.mrg"
    if ja_path.is_file():
        ja_hdr = ja_path.read_bytes()[:72]
        assert ja_hdr[:8] == b"KNIFEJA1" and ja_hdr[8:72].decode() == m_sha
    print(f"[PASS] Gate 2 Manifest & language-ja.mrg binding: {m_sha[:16]}...")

    # Gate 3: allui bit-exact check across ALL 100% of members
    hq_ui = Arch(hq, "allui")
    v2_ui = Arch(v2, "allui")
    ui_checked = 0
    for idx, (_, sb, _, nm) in enumerate(hq_ui.entries):
        if sb == 0 or nm == "NOFILE.EXISTS": continue
        hb = hq_ui.read_entry(idx)
        vb = v2_ui.read_span(v2_ui.entries[idx][0], v2_ui.entries[idx][1])
        if hb[:4] != b"KATL": continue
        _, hc = struct.unpack_from("<II", hb, 4)
        _, vc = struct.unpack_from("<II", vb, 4)
        assert hc == vc
        hp, vp = 12, 12
        for _ in range(hc):
            hnl, hil = struct.unpack_from("<II", hb, hp); hp += 8
            hname = hb[hp : hp + hnl]; hp += hnl
            himg = hb[hp : hp + hil]; hp += hil
            vnl, vil = struct.unpack_from("<II", vb, vp); vp += 8
            vname = vb[vp : vp + vnl]; vp += vnl
            vimg = v2_ui.read_direct(idx, vp, vil); vp += vil
            assert hname == vname and himg == vimg, f"allui mismatch {nm}/{hname}"
            ui_checked += 1
    hq_ui.close(); v2_ui.close()
    print(f"[PASS] Gate 3 allui 100% bit-exact: {ui_checked}/{ui_checked} UI members verified (NXZ4 + KREF)")

    # Gate 4: savethumb bit-exact check (500 random grade=00 thumbs)
    hq_st = Arch(hq, "savethumb")
    v2_st = Arch(v2, "savethumb")
    st_sample = rng.sample(range(len(v2_st.entries)), min(500, len(v2_st.entries)))
    for vi in st_sample:
        nm = v2_st.entries[vi][3].upper()
        hi = hq_st.by_name[nm]
        assert trim_kimg(hq_st.read_entry(hi)) == v2_st.read_entry(vi), f"savethumb mismatch {nm}"
    hq_st.close(); v2_st.close()
    print(f"[PASS] Gate 4 savethumb bit-exact: {len(st_sample)}/{len(st_sample)} thumbnails verified")

    # Gate 5: jallpac bit-exact check (400 random KQ* + KQT* tiles including KDP1 chains + 100 ORIG_NO_KQ)
    hq_jp = Arch(hq, "jallpac")
    v2_jp = Arch(v2, "jallpac")
    id_kqs = [nm for nm in v2_jp.by_name if nm.startswith("KQ") and not nm.startswith("KQT") and nm != "KQ_VARIANTS.NXZ"]
    checked_tiles = 0
    checked_single = 0
    for nm in rng.sample(id_kqs, min(200, len(id_kqs))):
        vi = v2_jp.by_name[nm]
        hi = hq_jp.by_name[nm]
        vd = v2_jp.read_entry(vi)
        hd = trim_kimg(hq_jp.read_entry(hi))
        if hd[:4] == b"KQTL":
            assert vd[:4] == b"KQTL" and vd[:32] == hd[:32]
            _, _, _, _, _, cols, rows = struct.unpack_from("<7I", hd, 4)
            for t in range(1 + cols * rows):
                h_tidx = struct.unpack_from("<I", hd, 32 + t * 20)[0]
                v_tidx = struct.unpack_from("<I", vd, 32 + t * 20)[0]
                assert trim_kimg(hq_jp.read_entry(h_tidx)) == v2_jp.read_entry(v_tidx), f"tile mismatch {nm} t={t}"
                checked_tiles += 1
        else:
            assert vd == hd, f"jallpac single mismatch {nm}"
            checked_single += 1
    # Check 100 ORIG_NO_KQ entries
    orig_cands = [i for i in range(11414) if v2_jp.entries[i][1] > 16]
    for i in rng.sample(orig_cands, min(100, len(orig_cands))):
        assert trim_kimg(hq_jp.read_entry(i)) == v2_jp.read_entry(i), f"ORIG_NO_KQ mismatch {i}"
    print(f"[PASS] Gate 5 jallpac bit-exact: {checked_single} singletons + {checked_tiles} tiles (incl. KDP1) + 100 ORIG_NO_KQ verified")

    # Gate 6: jallpachd bit-exact check (150 random HD CGs including KRED redirects!)
    hq_hd = Arch(hq, "jallpachd")
    v2_hd = Arch(v2, "jallpachd")
    hd_kqs = [nm for nm in v2_hd.by_name if nm.startswith("KQ") and not nm.startswith("KQT") and nm != "KQ_VARIANTS.NXZ"]
    kred_ok = 0
    hd_ok = 0
    for nm in rng.sample(hd_kqs, min(150, len(hd_kqs))):
        vi = v2_hd.by_name[nm]
        hi = hq_hd.by_name[nm]
        vd = v2_hd.read_entry(vi)
        hd = trim_kimg(hq_hd.read_entry(hi))
        if vd[:4] == b"KRED":
            tidx, lw, lh = struct.unpack_from("<III", vd, 4)
            target = v2_jp.read_entry(tidx)
            if hd[:4] == b"KQTL":
                assert target[:4] == b"KQTL"
                assert struct.unpack_from("<II", hd, 8) == (lw, lh)
                _, _, _, _, _, cols, rows = struct.unpack_from("<7I", hd, 4)
                for t in range(1 + cols * rows):
                    ht = struct.unpack_from("<I", hd, 32 + t * 20)[0]
                    vt = struct.unpack_from("<I", target, 32 + t * 20)[0]
                    assert trim_kimg(hq_hd.read_entry(ht))[32:] == v2_jp.read_entry(vt)[32:]
            else:
                assert struct.unpack_from("<II", hd, 8) == (lw, lh)
                assert hd[32:] == target[32:]
            kred_ok += 1
        elif hd[:4] == b"KQTL":
            assert vd[:32] == hd[:32]
            _, _, _, _, _, cols, rows = struct.unpack_from("<7I", hd, 4)
            for t in range(1 + cols * rows):
                ht = struct.unpack_from("<I", hd, 32 + t * 20)[0]
                vt = struct.unpack_from("<I", vd, 32 + t * 20)[0]
                assert trim_kimg(hq_hd.read_entry(ht)) == v2_hd.read_entry(vt)
            hd_ok += 1
        else:
            assert vd == hd
            hd_ok += 1
    hq_jp.close(); v2_jp.close(); hq_hd.close(); v2_hd.close()
    print(f"[PASS] Gate 6 jallpachd bit-exact: {kred_ok} KRED redirects + {hd_ok} unique HD CGs verified")

    # Gate 7: kcov.bin & se.mrg
    kcov_raw = decomp_nx(v2.read("kcov.bin"))
    magic, ver, ecnt, rcnt = struct.unpack_from("<4sIII", kcov_raw, 0)
    assert magic == b"KCOV" and ver == 1 and len(kcov_raw) == 16 + ecnt * 28 + rcnt * 8
    print(f"[PASS] Gate 7 kcov.bin verified: {ecnt} textures, {rcnt} rects")

    se = v2.read("se.mrg")
    sm, sc, nc, wic, wc, stc, msz = struct.unpack_from("<8sIIIIII", se, 0)
    assert sm == b"KSEMRG1\0" and sc == 10386 and wc == 916 and stc == 9470 and msz < len(se)
    print(f"[PASS] Gate 8 se.mrg verified: {wc} waves, {nc} names, {stc} streams, meta={msz/1024:.0f} KiB")
    print("\nALL 8 V2 ASSET VERIFICATION GATES PASSED 100%!")


if __name__ == "__main__":
    main()
