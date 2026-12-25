/* Fast LZ4 / Zstd decompression and DXT1/DXT5 field-planar de-interleaver.
 * Compiled natively with ARM Cortex-A9 NEON on Vita and host CC on desktop. */
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include "lz4.h"
#include "zstd.h"

#if defined(__ARM_NEON) || defined(__ARM_NEON__)
#include <arm_neon.h>
#endif

int32_t kfast_lz4_decompress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap) {
    if (!src || !dst || src_len > 0x7E000000u || dst_cap > 0x7E000000u) return -1;
    return (int32_t)LZ4_decompress_safe((const char *)src, (char *)dst, (int)src_len, (int)dst_cap);
}

int32_t kfast_zstd_decompress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap) {
    if (!src || !dst) return -1;
    size_t res = ZSTD_decompress((void *)dst, (size_t)dst_cap, (const void *)src, (size_t)src_len);
    if (ZSTD_isError(res) || res > 0x7E000000u) return -1;
    return (int32_t)res;
}

/* Field-planar DXT1: [ep: 4B * n][ix: 4B * n] -> interleaved [ep:4B, ix:4B] * n */
void kfast_unplanarize_dxt1(const uint8_t *src, uint8_t *dst, uint32_t nblocks) {
    const uint32_t *ep = (const uint32_t *)src;
    const uint32_t *ix = (const uint32_t *)(src + (size_t)nblocks * 4);
    uint32_t *out = (uint32_t *)dst;
    uint32_t i = 0;
#if defined(__ARM_NEON) || defined(__ARM_NEON__)
    for (; i + 4 <= nblocks; i += 4) {
        uint32x4x2_t pair;
        pair.val[0] = vld1q_u32(ep + i);
        pair.val[1] = vld1q_u32(ix + i);
        vst2q_u32(out + (size_t)i * 2, pair);
    }
#endif
    for (; i < nblocks; ++i) {
        uint32_t a, b;
        memcpy(&a, src + (size_t)i * 4, 4);
        memcpy(&b, src + (size_t)nblocks * 4 + (size_t)i * 4, 4);
        memcpy(dst + (size_t)i * 8, &a, 4);
        memcpy(dst + (size_t)i * 8 + 4, &b, 4);
    }
}

/* Field-planar DXT5: [aep:2B*n][aix:6B*n][cep:4B*n][cix:4B*n] -> 16B/block */
void kfast_unplanarize_dxt5(const uint8_t *src, uint8_t *dst, uint32_t nblocks) {
    const uint8_t *aep = src;
    const uint8_t *aix = aep + (size_t)nblocks * 2;
    const uint8_t *cep = aix + (size_t)nblocks * 6;
    const uint8_t *cix = cep + (size_t)nblocks * 4;
    uint32_t i = 0;
#if defined(__ARM_NEON) || defined(__ARM_NEON__)
    /* Interleave RGB (cep+cix) with NEON while stitching alpha 2+6 bytes cleanly. */
    for (; i + 4 <= nblocks; i += 4) {
        uint32x4x2_t rgb;
        rgb.val[0] = vld1q_u32((const uint32_t *)(cep + (size_t)i * 4));
        rgb.val[1] = vld1q_u32((const uint32_t *)(cix + (size_t)i * 4));
        uint32_t tmp[8];
        vst2q_u32(tmp, rgb);
        for (uint32_t k = 0; k < 4; ++k) {
            uint8_t *o = dst + (size_t)(i + k) * 16;
            memcpy(o, aep + (size_t)(i + k) * 2, 2);
            memcpy(o + 2, aix + (size_t)(i + k) * 6, 6);
            memcpy(o + 8, &tmp[k * 2], 8);
        }
    }
#endif
    for (; i < nblocks; ++i) {
        uint8_t *o = dst + (size_t)i * 16;
        memcpy(o, aep + (size_t)i * 2, 2);
        memcpy(o + 2, aix + (size_t)i * 6, 6);
        memcpy(o + 8, cep + (size_t)i * 4, 4);
        memcpy(o + 12, cix + (size_t)i * 4, 4);
    }
}
