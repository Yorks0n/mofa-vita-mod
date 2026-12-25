# Third-Party Notices (`knife-core/vendor`)

This directory contains vendored C decoding libraries used by the V2 asset formats (`NXZ4`, `NXZS`, `KDP1`) on PS Vita and host builds:

1. **LZ4 (`lz4.c`, `lz4.h`)**
   - Upstream: https://github.com/lz4/lz4
   - Copyright (C) Yann Collet
   - License: BSD 2-Clause License (see full license header inside `lz4.c` and `lz4.h`)

2. **Zstandard Single-File Decompressor (`zstddeclib.c`, `zstd.h`, `zstd_errors.h`)**
   - Upstream: https://github.com/facebook/zstd
   - Copyright (c) Meta Platforms, Inc. and affiliates.
   - License: Dual-licensed under BSD 3-Clause License and GPLv2 (see full license header inside `zstddeclib.c` and `zstd.h`); used here under the BSD 3-Clause License.

3. **ARM NEON / Scalar Field-Planar DXT Un-planarize Helper (`kfast_decode.c`)**
   - Part of `mofa-vita` V2 engine; licensed under MPL-2.0 (see `knife/LICENSE`).
