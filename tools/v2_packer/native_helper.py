"""Auto-build and load the native C acceleration helper (libv2tool.c)."""
from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

PACKER_DIR = Path(__file__).resolve().parent


def _shared_lib_path() -> Path:
    ext = ".dylib" if sys.platform == "darwin" else ".so"
    return PACKER_DIR / f"libv2tool{ext}"


def _pkg_flags(pkg: str) -> list[str]:
    if shutil.which("pkg-config"):
        res = subprocess.run(
            ["pkg-config", "--cflags", "--libs", pkg],
            capture_output=True, text=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.split()
    if sys.platform == "darwin" and shutil.which("brew"):
        res = subprocess.run(["brew", "--prefix", pkg], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            prefix = Path(res.stdout.strip())
            return [f"-I{prefix / 'include'}", f"-L{prefix / 'lib'}", f"-l{pkg}"]
    return [f"-l{pkg}"]


def ensure_libv2tool(force_rebuild: bool = False) -> Path:
    src = PACKER_DIR / "libv2tool.c"
    out = _shared_lib_path()
    if not force_rebuild and out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    cc = os.environ.get("CC") or shutil.which("clang") or shutil.which("gcc") or shutil.which("cc")
    if not cc:
        raise RuntimeError("C compiler (clang/gcc/cc) not found in PATH; set CC to compile libv2tool.c")
    shared_flag = "-dynamiclib" if sys.platform == "darwin" else "-shared"
    cmd = [cc, "-O3", "-fPIC", shared_flag, str(src), "-o", str(out), "-lm"]
    seen = set()
    for flag in _pkg_flags("liblz4") + _pkg_flags("libzstd"):
        # pkg-config uses liblz4/libzstd while brew prefix uses lz4/zstd
        if flag == "-lliblz4":
            flag = "-llz4"
        elif flag == "-llibzstd":
            flag = "-lzstd"
        if flag not in seen or not flag.startswith(("-I", "-L")):
            cmd.append(flag)
            seen.add(flag)
    # Fallback for macOS Homebrew when pkg-config lacks liblz4/libzstd .pc files
    if sys.platform == "darwin" and not any(f.startswith("-I") for f in cmd):
        for pkg in ("lz4", "zstd"):
            for flag in _pkg_flags(pkg):
                if flag not in cmd:
                    cmd.append(flag)
    print(f"[v2_packer] compiling {out.name} ({platform.system()} {platform.machine()})...", flush=True)
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to compile {src.name} (ensure liblz4 and libzstd headers/libs are installed).\n"
            f"Command: {' '.join(cmd)}\n{res.stderr}"
        )
    return out


def load_libv2tool(force_rebuild: bool = False) -> ctypes.CDLL:
    lib = ctypes.CDLL(str(ensure_libv2tool(force_rebuild=force_rebuild)))
    lib.v2_compress_nx.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_char_p, ctypes.c_uint32,
    ]
    lib.v2_compress_nx.restype = ctypes.c_int32

    lib.v2_decompress_nx.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32,
    ]
    lib.v2_decompress_nx.restype = ctypes.c_int32

    lib.v2_kdp1_diff_count.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint8,
    ]
    lib.v2_kdp1_diff_count.restype = ctypes.c_uint32

    lib.v2_kdp1_build.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint8, ctypes.c_uint16,
        ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
    ]
    lib.v2_kdp1_build.restype = ctypes.c_int32

    lib.v2_kcov_analyze_gxt.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint16), ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(ctypes.c_uint16),
        ctypes.POINTER(ctypes.c_uint16), ctypes.POINTER(ctypes.c_uint16),
    ]
    lib.v2_kcov_analyze_gxt.restype = ctypes.c_int32

    lib.v2_decode_dsp_channel.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_int16), ctypes.c_int16, ctypes.c_int16,
        ctypes.POINTER(ctypes.c_int16), ctypes.c_uint32, ctypes.c_uint32,
    ]
    lib.v2_decode_dsp_channel.restype = None

    lib.v2_tegra_deswizzle.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32,
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32,
    ]
    lib.v2_tegra_deswizzle.restype = ctypes.c_int32

    lib.v2_decode_bc4.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p,
    ]
    lib.v2_decode_bc4.restype = None

    lib.v2_resize_lanczos3_rgba.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32,
    ]
    lib.v2_resize_lanczos3_rgba.restype = ctypes.c_int32

    lib.v2_encode_gxt_dxt.argtypes = [
        ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int,
        ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
    ]
    lib.v2_encode_gxt_dxt.restype = ctypes.c_int32
    return lib
