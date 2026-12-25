#include <math.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <lz4.h>
#include <lz4hc.h>
#include <zstd.h>

static inline uint16_t rd16(const uint8_t *p) {
    uint16_t v; memcpy(&v, p, 2); return v;
}
static inline uint32_t rd32(const uint8_t *p) {
    uint32_t v; memcpy(&v, p, 4); return v;
}
static inline void wr16(uint8_t *p, uint16_t v) { memcpy(p, &v, 2); }
static inline void wr32(uint8_t *p, uint32_t v) { memcpy(p, &v, 4); }

static _Thread_local ZSTD_CCtx *tls_cctx = NULL;
static _Thread_local ZSTD_DCtx *tls_dctx = NULL;

static void planarize_dxt1(const uint8_t *src, uint8_t *dst, uint32_t nblocks) {
    uint8_t *ep = dst;
    uint8_t *ix = dst + (size_t)nblocks * 4;
    for (uint32_t i = 0; i < nblocks; ++i) {
        memcpy(ep + (size_t)i * 4, src + (size_t)i * 8, 4);
        memcpy(ix + (size_t)i * 4, src + (size_t)i * 8 + 4, 4);
    }
}

static void unplanarize_dxt1(const uint8_t *src, uint8_t *dst, uint32_t nblocks) {
    const uint8_t *ep = src;
    const uint8_t *ix = src + (size_t)nblocks * 4;
    for (uint32_t i = 0; i < nblocks; ++i) {
        memcpy(dst + (size_t)i * 8, ep + (size_t)i * 4, 4);
        memcpy(dst + (size_t)i * 8 + 4, ix + (size_t)i * 4, 4);
    }
}

static void planarize_dxt5(const uint8_t *src, uint8_t *dst, uint32_t nblocks) {
    uint8_t *aep = dst;
    uint8_t *aix = aep + (size_t)nblocks * 2;
    uint8_t *cep = aix + (size_t)nblocks * 6;
    uint8_t *cix = cep + (size_t)nblocks * 4;
    for (uint32_t i = 0; i < nblocks; ++i) {
        const uint8_t *b = src + (size_t)i * 16;
        memcpy(aep + (size_t)i * 2, b, 2);
        memcpy(aix + (size_t)i * 6, b + 2, 6);
        memcpy(cep + (size_t)i * 4, b + 8, 4);
        memcpy(cix + (size_t)i * 4, b + 12, 4);
    }
}

static void unplanarize_dxt5(const uint8_t *src, uint8_t *dst, uint32_t nblocks) {
    const uint8_t *aep = src;
    const uint8_t *aix = aep + (size_t)nblocks * 2;
    const uint8_t *cep = aix + (size_t)nblocks * 6;
    const uint8_t *cix = cep + (size_t)nblocks * 4;
    for (uint32_t i = 0; i < nblocks; ++i) {
        uint8_t *b = dst + (size_t)i * 16;
        memcpy(b, aep + (size_t)i * 2, 2);
        memcpy(b + 2, aix + (size_t)i * 6, 6);
        memcpy(b + 8, cep + (size_t)i * 4, 4);
        memcpy(b + 12, cix + (size_t)i * 4, 4);
    }
}

/* codec: 1=NXZ4 (LZ4HC), 2=NXZS (Zstd). planar_mode: 0=raw, 1=DXT1, 2=DXT5 */
int32_t v2_compress_nx(const uint8_t *src, uint32_t src_len, int codec, int level, int planar_mode,
                       uint8_t *dst, uint32_t dst_cap) {
    if (!src || !dst || dst_cap < 16) return -1;
    uint8_t *tmp = NULL;
    const uint8_t *in_ptr = src;
    uint32_t flags = 0;
    if (planar_mode == 1 || planar_mode == 2) {
        if (src_len >= 96 && memcmp(src, "KIMG", 4) == 0 && memcmp(src + 32, "GXT\0", 4) == 0) {
            uint32_t data_off = rd32(src + 44);
            uint32_t hdr_len = 32u + data_off;
            uint32_t bsz = (planar_mode == 1) ? 8u : 16u;
            if (hdr_len <= src_len && ((src_len - hdr_len) % bsz == 0)) {
                uint32_t nblocks = (src_len - hdr_len) / bsz;
                tmp = (uint8_t *)malloc(src_len);
                if (!tmp) return -2;
                memcpy(tmp, src, hdr_len);
                if (planar_mode == 1) planarize_dxt1(src + hdr_len, tmp + hdr_len, nblocks);
                else planarize_dxt5(src + hdr_len, tmp + hdr_len, nblocks);
                in_ptr = tmp;
                flags = (uint32_t)planar_mode;
            }
        }
    }
    int32_t comp_len = -1;
    if (codec == 1) {
        comp_len = LZ4_compress_HC((const char *)in_ptr, (char *)(dst + 16),
                                   (int)src_len, (int)(dst_cap - 16), level);
        if (comp_len <= 0) { free(tmp); return -3; }
        memcpy(dst, "NXZ4", 4);
    } else if (codec == 2) {
        if (!tls_cctx) tls_cctx = ZSTD_createCCtx();
        if (!tls_cctx) { free(tmp); return -4; }
        size_t z = ZSTD_compressCCtx(tls_cctx, dst + 16, dst_cap - 16, in_ptr, src_len, level);
        if (ZSTD_isError(z)) { free(tmp); return -5; }
        comp_len = (int32_t)z;
        memcpy(dst, "NXZS", 4);
    } else {
        free(tmp);
        return -6;
    }
    free(tmp);
    wr32(dst + 4, src_len);
    wr32(dst + 8, (uint32_t)comp_len);
    wr32(dst + 12, flags);
    return 16 + comp_len;
}

int32_t v2_decompress_nx(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap) {
    if (!src || !dst || src_len < 16) return -1;
    uint32_t unp = rd32(src + 4);
    uint32_t clen = rd32(src + 8);
    uint32_t flags = rd32(src + 12);
    if (unp > dst_cap || 16u + clen > src_len) return -2;
    uint32_t planar = flags & 3u;
    uint8_t *raw = planar ? (uint8_t *)malloc(unp) : dst;
    if (!raw) return -3;
    int32_t dec = -1;
    if (memcmp(src, "NXZ4", 4) == 0) {
        dec = LZ4_decompress_safe((const char *)(src + 16), (char *)raw, (int)clen, (int)unp);
    } else if (memcmp(src, "NXZS", 4) == 0) {
        if (!tls_dctx) tls_dctx = ZSTD_createDCtx();
        size_t z = ZSTD_decompressDCtx(tls_dctx, raw, unp, src + 16, clen);
        dec = ZSTD_isError(z) ? -1 : (int32_t)z;
    }
    if (dec != (int32_t)unp) {
        if (planar) free(raw);
        return -4;
    }
    if (planar) {
        uint32_t data_off = rd32(raw + 44);
        uint32_t hdr_len = 32u + data_off;
        uint32_t bsz = (planar == 1) ? 8u : 16u;
        uint32_t nblocks = (unp - hdr_len) / bsz;
        memcpy(dst, raw, hdr_len);
        if (planar == 1) unplanarize_dxt1(raw + hdr_len, dst + hdr_len, nblocks);
        else unplanarize_dxt5(raw + hdr_len, dst + hdr_len, nblocks);
        free(raw);
    }
    return (int32_t)unp;
}

uint32_t v2_kdp1_diff_count(const uint8_t *a, const uint8_t *b, uint32_t hdr_len, uint32_t nblocks, uint8_t bsz) {
    const uint8_t *pa = a + hdr_len;
    const uint8_t *pb = b + hdr_len;
    uint32_t diff = 0;
    if (bsz == 16) {
        for (uint32_t i = 0; i < nblocks; ++i) {
            if (memcmp(pa + (size_t)i * 16, pb + (size_t)i * 16, 16) != 0) ++diff;
        }
    } else {
        for (uint32_t i = 0; i < nblocks; ++i) {
            if (memcmp(pa + (size_t)i * 8, pb + (size_t)i * 8, 8) != 0) ++diff;
        }
    }
    return diff;
}

int32_t v2_kdp1_build(const uint8_t *base, uint32_t base_len, const uint8_t *target, uint32_t target_len,
                      uint32_t base_index, uint8_t mode, uint16_t hdr_len,
                      uint8_t *dst, uint32_t dst_cap, uint32_t *out_changed) {
    uint32_t bsz = (mode == 1) ? 8u : 16u;
    if (base_len != target_len || target_len < hdr_len || ((target_len - hdr_len) % bsz) != 0) return -1;
    uint32_t nblocks = (target_len - hdr_len) / bsz;
    uint32_t mask_len = (nblocks + 7u) / 8u;
    uint32_t changed = v2_kdp1_diff_count(base, target, hdr_len, nblocks, (uint8_t)bsz);
    uint32_t total = 16u + hdr_len + mask_len + changed * bsz;
    if (total > dst_cap) return -2;
    if (out_changed) *out_changed = changed;

    memcpy(dst, "KDP1", 4);
    wr32(dst + 4, base_index);
    dst[8] = mode;
    wr16(dst + 9, hdr_len);
    dst[11] = 0;
    wr32(dst + 12, nblocks);
    memcpy(dst + 16, target, hdr_len);
    uint8_t *mask = dst + 16 + hdr_len;
    memset(mask, 0, mask_len);
    uint8_t *payload = mask + mask_len;

    const uint8_t *pb = base + hdr_len;
    const uint8_t *pt = target + hdr_len;
    if (mode == 1) {
        uint8_t *ep = payload;
        uint8_t *ix = ep + (size_t)changed * 4;
        uint32_t ci = 0;
        for (uint32_t i = 0; i < nblocks; ++i) {
            if (memcmp(pb + (size_t)i * 8, pt + (size_t)i * 8, 8) != 0) {
                mask[i >> 3] |= (uint8_t)(1u << (i & 7u));
                memcpy(ep + (size_t)ci * 4, pt + (size_t)i * 8, 4);
                memcpy(ix + (size_t)ci * 4, pt + (size_t)i * 8 + 4, 4);
                ++ci;
            }
        }
    } else {
        uint8_t *aep = payload;
        uint8_t *aix = aep + (size_t)changed * 2;
        uint8_t *cep = aix + (size_t)changed * 6;
        uint8_t *cix = cep + (size_t)changed * 4;
        uint32_t ci = 0;
        for (uint32_t i = 0; i < nblocks; ++i) {
            const uint8_t *t = pt + (size_t)i * 16;
            if (memcmp(pb + (size_t)i * 16, t, 16) != 0) {
                mask[i >> 3] |= (uint8_t)(1u << (i & 7u));
                memcpy(aep + (size_t)ci * 2, t, 2);
                memcpy(aix + (size_t)ci * 6, t + 2, 6);
                memcpy(cep + (size_t)ci * 4, t + 8, 4);
                memcpy(cix + (size_t)ci * 4, t + 12, 4);
                ++ci;
            }
        }
    }
    return (int32_t)total;
}

/* Rectangular Morton block index matching Vita GXM / gxt_decode.rs */
static inline uint32_t morton_rect(uint32_t x, uint32_t y, uint32_t bw, uint32_t bh) {
    uint32_t min_d = bw < bh ? bw : bh;
    uint32_t k = 0;
    while ((1u << k) < min_d) ++k;
    uint32_t mask = (1u << k) - 1u;
    uint32_t mx = x & mask, my = y & mask;
    uint32_t idx = 0;
    for (uint32_t b = 0; b < k; ++b) {
        idx |= ((my >> b) & 1u) << (2u * b);
        idx |= ((mx >> b) & 1u) << (2u * b + 1u);
    }
    if (bw >= bh) {
        idx |= (x >> k) << (2u * k);
    } else {
        idx |= (y >> k) << (2u * k);
    }
    return idx;
}

static inline uint32_t next_pow2(uint32_t v) {
    if (v <= 1) return 1;
    v--;
    v |= v >> 1; v |= v >> 2; v |= v >> 4; v |= v >> 8; v |= v >> 16;
    return v + 1;
}

/* Classify a DXT5 alpha block: 0=all-zero (transparent), 1=partial, 2=all-255 (opaque) */
static inline uint8_t classify_dxt5_alpha(const uint8_t *blk) {
    uint8_t a0 = blk[0], a1 = blk[1];
    uint8_t pal[8];
    pal[0] = a0;
    pal[1] = a1;
    if (a0 > a1) {
        pal[2] = (uint8_t)((6 * a0 + 1 * a1) / 7);
        pal[3] = (uint8_t)((5 * a0 + 2 * a1) / 7);
        pal[4] = (uint8_t)((4 * a0 + 3 * a1) / 7);
        pal[5] = (uint8_t)((3 * a0 + 4 * a1) / 7);
        pal[6] = (uint8_t)((2 * a0 + 5 * a1) / 7);
        pal[7] = (uint8_t)((1 * a0 + 6 * a1) / 7);
    } else {
        pal[2] = (uint8_t)((4 * a0 + 1 * a1) / 5);
        pal[3] = (uint8_t)((3 * a0 + 2 * a1) / 5);
        pal[4] = (uint8_t)((2 * a0 + 3 * a1) / 5);
        pal[5] = (uint8_t)((1 * a0 + 4 * a1) / 5);
        pal[6] = 0;
        pal[7] = 255;
    }
    uint64_t bits = 0;
    for (int k = 0; k < 6; ++k) bits |= ((uint64_t)blk[2 + k]) << (8 * k);
    int all_zero = 1, all_255 = 1;
    for (int i = 0; i < 16; ++i) {
        uint8_t a = pal[(bits >> (3 * i)) & 7u];
        if (a != 0) all_zero = 0;
        if (a != 255) all_255 = 0;
    }
    if (all_zero) return 0;
    if (all_255) return 2;
    return 1;
}

/* Analyze a KIMG(codec=9)+GXT texture for KCOV sparse alpha rects & maximal opaque inner rect.
 * Returns 0 on success, <0 if not applicable. */
int32_t v2_kcov_analyze_gxt(const uint8_t *kimg, uint32_t kimg_len,
                            uint16_t *out_rects, uint32_t max_rects, uint32_t *out_rect_count,
                            uint16_t out_opaque[4], uint16_t *out_kind,
                            uint16_t *out_pw, uint16_t *out_ph) {
    *out_rect_count = 0;
    *out_kind = 0;
    memset(out_opaque, 0, 8);
    if (kimg_len < 96 || memcmp(kimg, "KIMG", 4) != 0 || memcmp(kimg + 32, "GXT\0", 4) != 0) return -1;
    uint32_t codec = rd32(kimg + 24);
    if (codec != 9) return -1;
    uint32_t pw = rd32(kimg + 16), ph = rd32(kimg + 20);
    if (pw == 0 || ph == 0 || pw > 2048 || ph > 2048) return -1;
    *out_pw = (uint16_t)pw;
    *out_ph = (uint16_t)ph;

    const uint8_t *gxt = kimg + 32;
    uint32_t data_off = rd32(gxt + 12);
    uint32_t tex_off = rd32(gxt + 32);
    uint32_t tex_sz = rd32(gxt + 36);
    uint32_t layout = rd32(gxt + 48);
    uint32_t fmt = rd32(gxt + 52);
    uint16_t gw = rd16(gxt + 56), gh = rd16(gxt + 58);
    if (gw != pw || gh != ph) return -1;
    if (32u + tex_off + tex_sz > kimg_len) return -1;
    const uint8_t *pix = kimg + 32u + tex_off;

    /* BC1 / DXT1 (0x85000000): check if fully opaque (all blocks c0 > c1) */
    if (fmt == 0x85000000u) {
        uint32_t nblk = tex_sz / 8u;
        int all_opaque = 1;
        for (uint32_t i = 0; i < nblk; ++i) {
            if (rd16(pix + (size_t)i * 8) <= rd16(pix + (size_t)i * 8 + 2)) {
                all_opaque = 0;
                break;
            }
        }
        if (all_opaque && pw >= 32 && ph >= 32) {
            *out_kind = 2;
            out_opaque[0] = 0; out_opaque[1] = 0;
            out_opaque[2] = (uint16_t)pw; out_opaque[3] = (uint16_t)ph;
            return 0;
        }
        return -1;
    }

    if (fmt != 0x87000000u) return -1; /* only BC3/DXT5 beyond BC1 */
    uint32_t bw_vis = (pw + 3u) / 4u;
    uint32_t bh_vis = (ph + 3u) / 4u;
    uint32_t bw_sto = next_pow2(pw < 4 ? 4 : pw) / 4u;
    uint32_t bh_sto = next_pow2(ph < 4 ? 4 : ph) / 4u;
    int swizzled = (layout == 0x00000000u || layout == 0xa0000000u);
    if (!swizzled) { bw_sto = bw_vis; bh_sto = bh_vis; }
    if ((size_t)bw_sto * bh_sto * 16u > tex_sz) return -1;

    uint8_t *cls = (uint8_t *)malloc((size_t)bw_vis * bh_vis);
    if (!cls) return -2;
    for (uint32_t by = 0; by < bh_vis; ++by) {
        for (uint32_t bx = 0; bx < bw_vis; ++bx) {
            uint32_t bi = swizzled ? morton_rect(bx, by, bw_sto, bh_sto) : (by * bw_sto + bx);
            cls[by * bw_vis + bx] = classify_dxt5_alpha(pix + (size_t)bi * 16u);
        }
    }

    /* 1) Largest axis-aligned opaque rectangle (4x4 block grid) */
    uint32_t *hist = (uint32_t *)calloc(bw_vis + 1, sizeof(uint32_t));
    uint32_t *stk = (uint32_t *)malloc((bw_vis + 1) * sizeof(uint32_t));
    uint32_t best_area = 0, best_x0 = 0, best_y0 = 0, best_x1 = 0, best_y1 = 0;
    for (uint32_t by = 0; by < bh_vis; ++by) {
        for (uint32_t bx = 0; bx < bw_vis; ++bx) {
            hist[bx] = (cls[by * bw_vis + bx] == 2) ? (hist[bx] + 1) : 0;
        }
        hist[bw_vis] = 0;
        uint32_t top = 0;
        for (uint32_t bx = 0; bx <= bw_vis; ++bx) {
            uint32_t h = hist[bx];
            while (top > 0 && hist[stk[top - 1]] > h) {
                uint32_t hh = hist[stk[--top]];
                uint32_t left = (top == 0) ? 0 : (stk[top - 1] + 1);
                uint32_t area = hh * (bx - left);
                if (area > best_area) {
                    best_area = area;
                    best_x0 = left; best_x1 = bx;
                    best_y0 = by + 1 - hh; best_y1 = by + 1;
                }
            }
            stk[top++] = bx;
        }
    }
    free(hist); free(stk);
    /* Inset by 1 block (4px) on non-edge borders for bilinear safety */
    if (best_area > 0) {
        uint32_t ox0 = best_x0 > 0 ? (best_x0 + 1) * 4u : 0u;
        uint32_t oy0 = best_y0 > 0 ? (best_y0 + 1) * 4u : 0u;
        uint32_t ox1 = best_x1 < bw_vis ? (best_x1 - 1) * 4u : pw;
        uint32_t oy1 = best_y1 < bh_vis ? (best_y1 - 1) * 4u : ph;
        if (ox1 > ox0 && oy1 > oy0) {
            uint64_t oarea = (uint64_t)(ox1 - ox0) * (oy1 - oy0);
            if (oarea * 4 >= (uint64_t)pw * ph && (ox1 - ox0) >= 32 && (oy1 - oy0) >= 32) {
                *out_kind |= 2u;
                out_opaque[0] = (uint16_t)ox0;
                out_opaque[1] = (uint16_t)oy0;
                out_opaque[2] = (uint16_t)ox1;
                out_opaque[3] = (uint16_t)oy1;
            }
        }
    }

    /* 2) Sparse alpha 16x16 cell grid (dilated by 1 block = 4px halo >= 2px) */
    uint32_t cw = (pw + 15u) / 16u;
    uint32_t ch = (ph + 15u) / 16u;
    uint8_t *grid = (uint8_t *)calloc((size_t)cw * ch, 1);
    for (uint32_t by = 0; by < bh_vis; ++by) {
        for (uint32_t bx = 0; bx < bw_vis; ++bx) {
            if (cls[by * bw_vis + bx] == 0) continue;
            uint32_t x0 = bx > 0 ? bx - 1 : 0;
            uint32_t y0 = by > 0 ? by - 1 : 0;
            uint32_t x1 = bx + 1 < bw_vis ? bx + 1 : bw_vis - 1;
            uint32_t y1 = by + 1 < bh_vis ? by + 1 : bh_vis - 1;
            for (uint32_t ny = y0; ny <= y1; ++ny) {
                uint32_t cy = ny / 4u;
                for (uint32_t nx = x0; nx <= x1; ++nx) {
                    grid[cy * cw + (nx / 4u)] = 1;
                }
            }
        }
    }
    free(cls);

    /* Greedy 2D rectangle merge on cell grid (horizontal runs merged vertically) */
    uint32_t rc = 0;
    uint64_t covered_px = 0;
    for (uint32_t cy = 0; cy < ch; ++cy) {
        for (uint32_t cx = 0; cx < cw; ++cx) {
            if (!grid[cy * cw + cx]) continue;
            uint32_t ex = cx;
            while (ex < cw && grid[cy * cw + ex]) ++ex;
            uint32_t ey = cy + 1;
            while (ey < ch) {
                int ok = 1;
                for (uint32_t x = cx; x < ex; ++x) {
                    if (!grid[ey * cw + x]) { ok = 0; break; }
                }
                if (!ok) break;
                ++ey;
            }
            for (uint32_t y = cy; y < ey; ++y)
                for (uint32_t x = cx; x < ex; ++x)
                    grid[y * cw + x] = 0;

            uint16_t rx0 = (uint16_t)(cx * 16u);
            uint16_t ry0 = (uint16_t)(cy * 16u);
            uint16_t rx1 = (uint16_t)(ex * 16u > pw ? pw : ex * 16u);
            uint16_t ry1 = (uint16_t)(ey * 16u > ph ? ph : ey * 16u);
            covered_px += (uint64_t)(rx1 - rx0) * (ry1 - ry0);
            if (rc < max_rects) {
                out_rects[rc * 4 + 0] = rx0;
                out_rects[rc * 4 + 1] = ry0;
                out_rects[rc * 4 + 2] = rx1;
                out_rects[rc * 4 + 3] = ry1;
            }
            ++rc;
        }
    }
    free(grid);

    /* Only emit sparse coverage if it genuinely saves >= 18% fillrate and stays <= max_rects */
    if (rc > 0 && rc <= max_rects && covered_px * 100 < (uint64_t)pw * ph * 82) {
        *out_kind |= 1u;
        *out_rect_count = rc;
    } else {
        *out_rect_count = 0;
    }
    return (*out_kind != 0) ? 0 : -1;
}

/* Nintendo DSP-ADPCM channel decoder -> interleaved int16_t PCM */
void v2_decode_dsp_channel(const uint8_t *src, uint32_t src_len, uint32_t samples,
                           const int16_t coefs[16], int16_t h1_in, int16_t h2_in,
                           int16_t *dst, uint32_t stride, uint32_t ch_offset) {
    int32_t h1 = h1_in, h2 = h2_in;
    uint32_t i = 0;
    uint32_t nframes = src_len / 8u;
    for (uint32_t f = 0; f < nframes && i < samples; ++f) {
        const uint8_t *fr = src + (size_t)f * 8u;
        uint8_t header = fr[0];
        int32_t scale = 1 << (header & 0xF);
        uint32_t ci = (header >> 4) & 7u;
        int32_t c1 = coefs[ci * 2], c2 = coefs[ci * 2 + 1];
        for (int b = 1; b < 8 && i < samples; ++b) {
            uint8_t byte = fr[b];
            for (int k = 0; k < 2 && i < samples; ++k) {
                int32_t nib = (k == 0) ? (byte >> 4) : (byte & 0xF);
                if (nib >= 8) nib -= 16;
                int32_t s = ((nib * scale) << 11) + 1024 + c1 * h1 + c2 * h2;
                s >>= 11;
                if (s < -32768) s = -32768;
                if (s > 32767) s = 32767;
                h2 = h1;
                h1 = s;
                dst[(size_t)i * stride + ch_offset] = (int16_t)s;
                ++i;
            }
        }
    }
    for (; i < samples; ++i) dst[(size_t)i * stride + ch_offset] = 0;
}

/* ============================================================================
 * Switch BNTX Tegra deswizzle, BC4 decode, associated-alpha Lanczos3 resize,
 * and single-pass perceptual BC1/BC3 Vita GXM Morton-swizzled GXT encoder.
 * ============================================================================ */

int32_t v2_tegra_deswizzle(const uint8_t *src, uint32_t src_len,
                           uint8_t *dst, uint32_t wb, uint32_t hb,
                           uint32_t bpb, uint32_t bh) {
    if (!src || !dst || !wb || !hb || !bpb || !bh) return -1;
    uint32_t gobs = (wb * bpb + 63u) / 64u;
    for (uint32_t y = 0; y < hb; ++y) {
        uint32_t y_blk = (y / (8u * bh)) * 512u * bh * gobs
                       + ((y % (8u * bh)) / 8u) * 512u
                       + ((y % 8u) / 2u) * 64u
                       + (y % 2u) * 16u;
        for (uint32_t x = 0; x < wb; ++x) {
            uint32_t xb = x * bpb;
            size_t addr = (size_t)y_blk
                        + (size_t)(xb / 64u) * 512u * bh
                        + (size_t)((xb % 64u) / 32u) * 256u
                        + (size_t)((xb % 32u) / 16u) * 32u
                        + (size_t)(xb % 16u);
            if (addr + bpb > (size_t)src_len) return -2;
            memcpy(dst + ((size_t)y * wb + x) * bpb, src + addr, bpb);
        }
    }
    return 0;
}

void v2_decode_bc4(const uint8_t *linear, uint32_t w, uint32_t h, uint8_t *out_rgba) {
    static const int32_t six[6] = {9363, 18724, 28086, 37450, 46812, 56173};
    static const int32_t four[4] = {13107, 26215, 39321, 52429};
    uint32_t wb = (w + 3u) / 4u, hb = (h + 3u) / 4u;
    for (uint32_t by = 0; by < hb; ++by) {
        for (uint32_t bx = 0; bx < wb; ++bx) {
            const uint8_t *blk = linear + ((size_t)by * wb + bx) * 8u;
            int32_t a = blk[0], b = blk[1];
            uint8_t pal[8];
            pal[0] = (uint8_t)a;
            pal[1] = (uint8_t)b;
            if (a > b) {
                for (int i = 0; i < 6; ++i)
                    pal[i + 2] = (uint8_t)((six[5 - i] * a + six[i] * b + 32768) >> 16);
            } else {
                for (int i = 0; i < 4; ++i)
                    pal[i + 2] = (uint8_t)((four[3 - i] * a + four[i] * b + 32768) >> 16);
                pal[6] = 0;
                pal[7] = 255;
            }
            uint64_t bits = 0;
            for (int i = 0; i < 6; ++i) bits |= (uint64_t)blk[i + 2] << (8 * i);
            for (uint32_t py = 0; py < 4; ++py) {
                uint32_t yy = by * 4u + py;
                if (yy >= h) continue;
                for (uint32_t px = 0; px < 4; ++px) {
                    uint32_t xx = bx * 4u + px;
                    if (xx >= w) continue;
                    uint8_t v = pal[(bits >> (3 * (py * 4u + px))) & 7u];
                    uint8_t *p = out_rgba + ((size_t)yy * w + xx) * 4u;
                    p[0] = v; p[1] = v; p[2] = v; p[3] = 255;
                }
            }
        }
    }
}

static inline float lanczos3_kernel(float x) {
    x = fabsf(x);
    if (x < 1e-6f) return 1.0f;
    if (x >= 3.0f) return 0.0f;
    const float pi = 3.14159265358979323846f;
    float px = pi * x;
    float px3 = px / 3.0f;
    return (sinf(px) / px) * (sinf(px3) / px3);
}

typedef struct {
    int32_t *bounds; /* 2 * dst_len: [start, count] */
    float *weights;
    int32_t max_k;
} Filter1D;

static int build_lanczos3_filter(Filter1D *f, uint32_t src_len, uint32_t dst_len) {
    float scale = (float)src_len / (float)dst_len;
    float filter_scale = scale > 1.0f ? scale : 1.0f;
    float support = 3.0f * filter_scale;
    int32_t ksize = (int32_t)ceilf(support) * 2 + 2;
    f->bounds = (int32_t *)malloc((size_t)dst_len * 2 * sizeof(int32_t));
    f->weights = (float *)malloc((size_t)dst_len * (size_t)ksize * sizeof(float));
    f->max_k = ksize;
    if (!f->bounds || !f->weights) {
        free(f->bounds); free(f->weights);
        f->bounds = NULL; f->weights = NULL;
        return -1;
    }
    for (uint32_t i = 0; i < dst_len; ++i) {
        float center = ((float)i + 0.5f) * scale;
        int32_t left = (int32_t)floorf(center - support);
        int32_t right = (int32_t)ceilf(center + support);
        if (left < 0) left = 0;
        if (right > (int32_t)src_len) right = (int32_t)src_len;
        int32_t count = right - left;
        if (count > ksize) count = ksize;
        float *w = f->weights + (size_t)i * (size_t)ksize;
        float sum = 0.0f;
        for (int32_t k = 0; k < count; ++k) {
            float d = ((float)(left + k) + 0.5f - center) / filter_scale;
            float kw = lanczos3_kernel(d);
            w[k] = kw;
            sum += kw;
        }
        if (fabsf(sum) > 1e-8f) {
            float inv = 1.0f / sum;
            for (int32_t k = 0; k < count; ++k) w[k] *= inv;
        }
        f->bounds[i * 2 + 0] = left;
        f->bounds[i * 2 + 1] = count;
    }
    return 0;
}

static void free_filter(Filter1D *f) {
    free(f->bounds); free(f->weights);
    f->bounds = NULL; f->weights = NULL;
}

static inline uint8_t clamp_u8(float v) {
    if (v <= 0.0f) return 0;
    if (v >= 255.0f) return 255;
    return (uint8_t)lroundf(v);
}

int32_t v2_resize_lanczos3_rgba(const uint8_t *src, uint32_t sw, uint32_t sh,
                                uint8_t *dst, uint32_t dw, uint32_t dh) {
    if (!src || !dst || !sw || !sh || !dw || !dh) return -1;
    if (sw == dw && sh == dh) {
        memcpy(dst, src, (size_t)sw * sh * 4u);
        return 0;
    }
    int opaque = 1;
    size_t npx = (size_t)sw * sh;
    for (size_t i = 0; i < npx; ++i) {
        if (src[i * 4u + 3u] != 255u) { opaque = 0; break; }
    }
    Filter1D fx, fy;
    if (build_lanczos3_filter(&fx, sw, dw) != 0) return -2;
    if (build_lanczos3_filter(&fy, sh, dh) != 0) { free_filter(&fx); return -2; }

    if (opaque) {
        float *tmp = (float *)malloc((size_t)sh * dw * 3u * sizeof(float));
        if (!tmp) { free_filter(&fx); free_filter(&fy); return -3; }
        for (uint32_t y = 0; y < sh; ++y) {
            const uint8_t *srow = src + (size_t)y * sw * 4u;
            float *trow = tmp + (size_t)y * dw * 3u;
            for (uint32_t x = 0; x < dw; ++x) {
                int32_t left = fx.bounds[x * 2], cnt = fx.bounds[x * 2 + 1];
                const float *w = fx.weights + (size_t)x * (size_t)fx.max_k;
                float r = 0, g = 0, b = 0;
                for (int32_t k = 0; k < cnt; ++k) {
                    const uint8_t *p = srow + (size_t)(left + k) * 4u;
                    float wk = w[k];
                    r += wk * p[0]; g += wk * p[1]; b += wk * p[2];
                }
                trow[x * 3u + 0u] = r; trow[x * 3u + 1u] = g; trow[x * 3u + 2u] = b;
            }
        }
        for (uint32_t y = 0; y < dh; ++y) {
            int32_t top = fy.bounds[y * 2], cnt = fy.bounds[y * 2 + 1];
            const float *w = fy.weights + (size_t)y * (size_t)fy.max_k;
            uint8_t *drow = dst + (size_t)y * dw * 4u;
            for (uint32_t x = 0; x < dw; ++x) {
                float r = 0, g = 0, b = 0;
                for (int32_t k = 0; k < cnt; ++k) {
                    const float *tp = tmp + ((size_t)(top + k) * dw + x) * 3u;
                    float wk = w[k];
                    r += wk * tp[0]; g += wk * tp[1]; b += wk * tp[2];
                }
                drow[x * 4u + 0u] = clamp_u8(r);
                drow[x * 4u + 1u] = clamp_u8(g);
                drow[x * 4u + 2u] = clamp_u8(b);
                drow[x * 4u + 3u] = 255u;
            }
        }
        free(tmp);
    } else {
        /* 7 channels in temp: premult R,G,B, alpha, and plain R,G,B (for hidden RGB at alpha==0) */
        float *tmp = (float *)malloc((size_t)sh * dw * 7u * sizeof(float));
        if (!tmp) { free_filter(&fx); free_filter(&fy); return -3; }
        for (uint32_t y = 0; y < sh; ++y) {
            const uint8_t *srow = src + (size_t)y * sw * 4u;
            float *trow = tmp + (size_t)y * dw * 7u;
            for (uint32_t x = 0; x < dw; ++x) {
                int32_t left = fx.bounds[x * 2], cnt = fx.bounds[x * 2 + 1];
                const float *w = fx.weights + (size_t)x * (size_t)fx.max_k;
                float pr = 0, pg = 0, pb = 0, pa = 0, ur = 0, ug = 0, ub = 0;
                for (int32_t k = 0; k < cnt; ++k) {
                    const uint8_t *p = srow + (size_t)(left + k) * 4u;
                    float wk = w[k];
                    float a = p[3] * (1.0f / 255.0f);
                    float wa = wk * a;
                    pr += wa * p[0]; pg += wa * p[1]; pb += wa * p[2]; pa += wa;
                    ur += wk * p[0]; ug += wk * p[1]; ub += wk * p[2];
                }
                float *tp = trow + (size_t)x * 7u;
                tp[0] = pr; tp[1] = pg; tp[2] = pb; tp[3] = pa;
                tp[4] = ur; tp[5] = ug; tp[6] = ub;
            }
        }
        for (uint32_t y = 0; y < dh; ++y) {
            int32_t top = fy.bounds[y * 2], cnt = fy.bounds[y * 2 + 1];
            const float *w = fy.weights + (size_t)y * (size_t)fy.max_k;
            uint8_t *drow = dst + (size_t)y * dw * 4u;
            for (uint32_t x = 0; x < dw; ++x) {
                float pr = 0, pg = 0, pb = 0, pa = 0, ur = 0, ug = 0, ub = 0;
                for (int32_t k = 0; k < cnt; ++k) {
                    const float *tp = tmp + ((size_t)(top + k) * dw + x) * 7u;
                    float wk = w[k];
                    pr += wk * tp[0]; pg += wk * tp[1]; pb += wk * tp[2]; pa += wk * tp[3];
                    ur += wk * tp[4]; ug += wk * tp[5]; ub += wk * tp[6];
                }
                float ac = pa < 0.0f ? 0.0f : (pa > 1.0f ? 1.0f : pa);
                float r, g, b;
                if (ac > (1.0f / 510.0f)) {
                    float inv = 1.0f / (pa > 1e-8f ? pa : 1e-8f);
                    r = pr * inv; g = pg * inv; b = pb * inv;
                } else {
                    r = ur; g = ug; b = ub;
                }
                drow[x * 4u + 0u] = clamp_u8(r);
                drow[x * 4u + 1u] = clamp_u8(g);
                drow[x * 4u + 2u] = clamp_u8(b);
                drow[x * 4u + 3u] = clamp_u8(ac * 255.0f);
            }
        }
        free(tmp);
    }
    free_filter(&fx);
    free_filter(&fy);
    return 0;
}

static inline uint32_t next_pow2_u32(uint32_t v) {
    uint32_t p = 4u;
    while (p < v && p < 4096u) p <<= 1;
    return p;
}

static inline uint32_t morton_spread(uint32_t x) {
    x = (x | (x << 8)) & 0x00ff00ffu;
    x = (x | (x << 4)) & 0x0f0f0f0fu;
    x = (x | (x << 2)) & 0x33333333u;
    x = (x | (x << 1)) & 0x55555555u;
    return x;
}

static inline uint16_t pack_rgb565(float r, float g, float b) {
    int ir = (int)lroundf(fminf(255.0f, fmaxf(0.0f, r)));
    int ig = (int)lroundf(fminf(255.0f, fmaxf(0.0f, g)));
    int ib = (int)lroundf(fminf(255.0f, fmaxf(0.0f, b)));
    return (uint16_t)((((ir * 31 + 127) / 255) << 11)
                    | (((ig * 63 + 127) / 255) << 5)
                    |  ((ib * 31 + 127) / 255));
}

static inline void unpack_rgb565(uint16_t c, float out[3]) {
    uint32_t r = (c >> 11) & 31u, g = (c >> 5) & 63u, b = c & 31u;
    out[0] = (float)((r << 3) | (r >> 2));
    out[1] = (float)((g << 2) | (g >> 4));
    out[2] = (float)((b << 3) | (b >> 2));
}

static double eval_rgb_block(uint16_t e0, uint16_t e1, const float pix[16][3],
                             const float pw[16], uint32_t *out_idx,
                             uint16_t *out_e0, uint16_t *out_e1) {
    if (e0 < e1) { uint16_t t = e0; e0 = e1; e1 = t; }
    *out_e0 = e0; *out_e1 = e1;
    float p[4][3];
    unpack_rgb565(e0, p[0]);
    unpack_rgb565(e1, p[1]);
    if (e0 > e1) {
        for (int c = 0; c < 3; ++c) {
            p[2][c] = floorf((2.0f * p[0][c] + p[1][c]) / 3.0f);
            p[3][c] = floorf((p[0][c] + 2.0f * p[1][c]) / 3.0f);
        }
    } else {
        for (int c = 0; c < 3; ++c) {
            p[2][c] = p[0][c];
            p[3][c] = p[0][c];
        }
    }
    int nchoice = (e0 > e1) ? 4 : 1;
    uint32_t idx = 0;
    double err = 0.0;
    for (int i = 0; i < 16; ++i) {
        double best = 1e30;
        uint32_t bi = 0;
        for (int j = 0; j < nchoice; ++j) {
            double dr = pix[i][0] - p[j][0];
            double dg = pix[i][1] - p[j][1];
            double db = pix[i][2] - p[j][2];
            double d = 3.0 * dr * dr + 6.0 * dg * dg + 1.0 * db * db;
            if (d < best) { best = d; bi = (uint32_t)j; }
        }
        idx |= bi << (2 * i);
        err += best * (double)pw[i];
    }
    *out_idx = idx;
    return err;
}

static void encode_dxt_rgb_block(const uint8_t rgba[64], int alpha_weighted, uint8_t out[8]) {
    float pix[16][3], pw[16];
    float wsum = 0.0f;
    for (int i = 0; i < 16; ++i) {
        pix[i][0] = rgba[i * 4 + 0];
        pix[i][1] = rgba[i * 4 + 1];
        pix[i][2] = rgba[i * 4 + 2];
        float a = alpha_weighted ? (rgba[i * 4 + 3] * (1.0f / 255.0f)) : 1.0f;
        pw[i] = a * a;
        wsum += pw[i];
    }
    if (wsum < 1e-6f) {
        for (int i = 0; i < 16; ++i) pw[i] = 1.0f;
        wsum = 16.0f;
    }

    float mean[3] = {0, 0, 0};
    for (int i = 0; i < 16; ++i)
        for (int c = 0; c < 3; ++c) mean[c] += pw[i] * pix[i][c];
    for (int c = 0; c < 3; ++c) mean[c] /= wsum;

    /* Weighted covariance in perceptual space (sqrt(3), sqrt(6), 1) */
    const float sc[3] = {1.7320508f, 2.4494897f, 1.0f};
    float cov[6] = {0}; /* xx, xy, xz, yy, yz, zz */
    float lo[3] = {255, 255, 255}, hi[3] = {0, 0, 0};
    for (int i = 0; i < 16; ++i) {
        if (pw[i] <= 0.0f) continue;
        float d[3];
        for (int c = 0; c < 3; ++c) {
            if (pix[i][c] < lo[c]) lo[c] = pix[i][c];
            if (pix[i][c] > hi[c]) hi[c] = pix[i][c];
            d[c] = (pix[i][c] - mean[c]) * sc[c];
        }
        float w = pw[i];
        cov[0] += w * d[0] * d[0]; cov[1] += w * d[0] * d[1]; cov[2] += w * d[0] * d[2];
        cov[3] += w * d[1] * d[1]; cov[4] += w * d[1] * d[2]; cov[5] += w * d[2] * d[2];
    }

    uint16_t best_e0 = 0, best_e1 = 0;
    uint32_t best_idx = 0;
    double best_err = 1e30;

    if (hi[0] == lo[0] && hi[1] == lo[1] && hi[2] == lo[2]) {
        uint16_t c = pack_rgb565(mean[0], mean[1], mean[2]);
        wr16(out, c); wr16(out + 2, c); wr32(out + 4, 0);
        return;
    }

    /* Power iteration for principal axis */
    float ax[3] = {hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]};
    for (int c = 0; c < 3; ++c) ax[c] *= sc[c];
    for (int it = 0; it < 6; ++it) {
        float nx = cov[0] * ax[0] + cov[1] * ax[1] + cov[2] * ax[2];
        float ny = cov[1] * ax[0] + cov[3] * ax[1] + cov[4] * ax[2];
        float nz = cov[2] * ax[0] + cov[4] * ax[1] + cov[5] * ax[2];
        float nrm = sqrtf(nx * nx + ny * ny + nz * nz);
        if (nrm < 1e-8f) break;
        ax[0] = nx / nrm; ax[1] = ny / nrm; ax[2] = nz / nrm;
    }

    int imin = 0, imax = 0;
    float pmin = 1e30f, pmax = -1e30f;
    for (int i = 0; i < 16; ++i) {
        if (pw[i] <= 0.0f) continue;
        float proj = (pix[i][0] - mean[0]) * sc[0] * ax[0]
                   + (pix[i][1] - mean[1]) * sc[1] * ax[1]
                   + (pix[i][2] - mean[2]) * sc[2] * ax[2];
        if (proj < pmin) { pmin = proj; imin = i; }
        if (proj > pmax) { pmax = proj; imax = i; }
    }

    /* Try PCA extremes + bounding box extremes as initial seeds */
    uint16_t seeds[2][2] = {
        {pack_rgb565(pix[imax][0], pix[imax][1], pix[imax][2]),
         pack_rgb565(pix[imin][0], pix[imin][1], pix[imin][2])},
        {pack_rgb565(hi[0], hi[1], hi[2]), pack_rgb565(lo[0], lo[1], lo[2])}
    };
    for (int s = 0; s < 2; ++s) {
        uint16_t te0, te1; uint32_t tidx;
        double e = eval_rgb_block(seeds[s][0], seeds[s][1], pix, pw, &tidx, &te0, &te1);
        if (e < best_err) { best_err = e; best_e0 = te0; best_e1 = te1; best_idx = tidx; }
    }

    /* 4 rounds of weighted least-squares endpoint optimization */
    static const float wt_a[4] = {1.0f, 0.0f, 2.0f / 3.0f, 1.0f / 3.0f};
    for (int it = 0; it < 4; ++it) {
        double aa = 0, bb = 0, ab = 0;
        double axr[3] = {0}, bxr[3] = {0};
        for (int i = 0; i < 16; ++i) {
            uint32_t ix = (best_idx >> (2 * i)) & 3u;
            double a = wt_a[ix], b = 1.0 - a, w = pw[i];
            aa += w * a * a; bb += w * b * b; ab += w * a * b;
            for (int c = 0; c < 3; ++c) {
                axr[c] += w * a * pix[i][c];
                bxr[c] += w * b * pix[i][c];
            }
        }
        double det = aa * bb - ab * ab;
        if (det <= 1e-6) break;
        float c0[3], c1[3];
        for (int c = 0; c < 3; ++c) {
            c0[c] = (float)((axr[c] * bb - bxr[c] * ab) / det);
            c1[c] = (float)((bxr[c] * aa - axr[c] * ab) / det);
        }
        uint16_t te0, te1; uint32_t tidx;
        double e = eval_rgb_block(pack_rgb565(c0[0], c0[1], c0[2]),
                                  pack_rgb565(c1[0], c1[1], c1[2]),
                                  pix, pw, &tidx, &te0, &te1);
        if (e + 1e-6 < best_err) { best_err = e; best_e0 = te0; best_e1 = te1; best_idx = tidx; }
        else break;
    }

    /* +-1 RGB565 coordinate polish */
    for (int ep = 0; ep < 2 && best_err > 0.0; ++ep) {
        uint16_t cur = (ep == 0) ? best_e0 : best_e1;
        int cr = (cur >> 11) & 31, cg = (cur >> 5) & 63, cb = cur & 31;
        static const int deltas[6][3] = {
            {-1,0,0}, {1,0,0}, {0,-1,0}, {0,1,0}, {0,0,-1}, {0,0,1}
        };
        for (int d = 0; d < 6; ++d) {
            int nr = cr + deltas[d][0], ng = cg + deltas[d][1], nb = cb + deltas[d][2];
            if (nr < 0 || nr > 31 || ng < 0 || ng > 63 || nb < 0 || nb > 31) continue;
            uint16_t cand = (uint16_t)((nr << 11) | (ng << 5) | nb);
            uint16_t te0, te1; uint32_t tidx;
            double e = eval_rgb_block(ep == 0 ? cand : best_e0,
                                      ep == 1 ? cand : best_e1,
                                      pix, pw, &tidx, &te0, &te1);
            if (e + 1e-6 < best_err) {
                best_err = e; best_e0 = te0; best_e1 = te1; best_idx = tidx;
            }
        }
    }

    wr16(out, best_e0);
    wr16(out + 2, best_e1);
    wr32(out + 4, best_idx);
}

static uint64_t eval_alpha_mode(uint8_t a0, uint8_t a1, const uint8_t alphas[16], uint64_t *out_bits) {
    uint8_t pal[8];
    pal[0] = a0; pal[1] = a1;
    if (a0 > a1) {
        for (int i = 0; i < 6; ++i)
            pal[i + 2] = (uint8_t)(((6 - i) * (int)a0 + (1 + i) * (int)a1 + 3) / 7);
    } else {
        for (int i = 0; i < 4; ++i)
            pal[i + 2] = (uint8_t)(((4 - i) * (int)a0 + (1 + i) * (int)a1 + 2) / 5);
        pal[6] = 0;
        pal[7] = 255;
    }
    uint64_t bits = 0, err = 0;
    for (int i = 0; i < 16; ++i) {
        int a = alphas[i];
        int best_d = 1 << 30, bi = 0;
        for (int j = 0; j < 8; ++j) {
            int d = a - (int)pal[j];
            int d2 = d * d;
            if (d2 < best_d) { best_d = d2; bi = j; }
        }
        bits |= (uint64_t)bi << (3 * i);
        err += (uint64_t)best_d;
    }
    *out_bits = bits;
    return err;
}

static void encode_dxt5_alpha_block(const uint8_t rgba[64], uint8_t out[8]) {
    uint8_t a[16];
    uint8_t lo = 255, hi = 0;
    uint8_t lo_mid = 255, hi_mid = 0;
    int has_mid = 0;
    for (int i = 0; i < 16; ++i) {
        uint8_t v = rgba[i * 4 + 3];
        a[i] = v;
        if (v < lo) lo = v;
        if (v > hi) hi = v;
        if (v > 0 && v < 255) {
            has_mid = 1;
            if (v < lo_mid) lo_mid = v;
            if (v > hi_mid) hi_mid = v;
        }
    }
    if (lo == hi) {
        out[0] = lo; out[1] = lo;
        memset(out + 2, 0, 6);
        return;
    }
    /* Mode 8-alpha (a0 > a1) */
    uint64_t bits8 = 0;
    uint64_t err8 = eval_alpha_mode(hi, lo, a, &bits8);
    uint8_t best0 = hi, best1 = lo;
    uint64_t best_bits = bits8, best_err = err8;

    /* Mode 6-alpha (a0 <= a1, preserves exact 0 and 255) */
    uint8_t m0 = has_mid ? lo_mid : 0;
    uint8_t m1 = has_mid ? hi_mid : 255;
    if (m0 > m1) { uint8_t t = m0; m0 = m1; m1 = t; }
    uint64_t bits6 = 0;
    uint64_t err6 = eval_alpha_mode(m0, m1, a, &bits6);
    if (err6 < best_err) {
        best_err = err6; best0 = m0; best1 = m1; best_bits = bits6;
    }
    out[0] = best0;
    out[1] = best1;
    for (int i = 0; i < 6; ++i) out[2 + i] = (uint8_t)((best_bits >> (8 * i)) & 0xFFu);
}

int32_t v2_encode_gxt_dxt(const uint8_t *rgba, uint32_t w, uint32_t h, int force_bc3,
                          uint8_t *out_gxt, uint32_t out_cap, uint32_t *out_fmt) {
    if (!rgba || !out_gxt || !w || !h || w > 2048u || h > 2048u) return -1;
    int opaque = !force_bc3;
    if (opaque) {
        size_t npx = (size_t)w * h;
        for (size_t i = 0; i < npx; ++i) {
            if (rgba[i * 4u + 3u] != 255u) { opaque = 0; break; }
        }
    }
    uint32_t bw = next_pow2_u32(w);
    uint32_t bh = next_pow2_u32(h);
    uint32_t wb = bw / 4u, hb = bh / 4u;
    uint32_t bpe = opaque ? 8u : 16u;
    uint32_t fmt = opaque ? 0x85000000u : 0x87000000u;
    uint32_t payload_len = wb * hb * bpe;
    if (64u + payload_len > out_cap) return -2;

    /* 64-byte Vita GXT header (GXT\0, v1.0000003, 1 texture, swizzled 0xa0000000) */
    memset(out_gxt, 0, 64u);
    wr32(out_gxt + 0, 0x00545847u);
    wr32(out_gxt + 4, 0x10000003u);
    wr32(out_gxt + 8, 1u);
    wr32(out_gxt + 12, 64u);
    wr32(out_gxt + 16, payload_len);
    wr32(out_gxt + 32, 64u);
    wr32(out_gxt + 36, payload_len);
    wr32(out_gxt + 40, 0xffffffffu);
    wr32(out_gxt + 44, 0u);
    wr32(out_gxt + 48, 0xa0000000u);
    wr32(out_gxt + 52, fmt);
    wr16(out_gxt + 56, (uint16_t)w);
    wr16(out_gxt + 58, (uint16_t)h);
    out_gxt[60] = 1u;

    uint8_t *payload = out_gxt + 64u;
    /* Keep (w+4, h+4) bilinear clamp guard band; zero unreachable POT dead blocks */
    uint32_t gw = (w + 4u) < bw ? (w + 4u) : bw;
    uint32_t gh = (h + 4u) < bh ? (h + 4u) : bh;
    uint32_t tile = wb < hb ? wb : hb;

    for (uint32_t by = 0; by < hb; ++by) {
        for (uint32_t bx = 0; bx < wb; ++bx) {
            uint32_t m = ((bx / tile) + (by / tile) * (wb / tile)) * tile * tile
                       + (morton_spread(bx % tile) << 1) + morton_spread(by % tile);
            uint8_t *dst_blk = payload + (size_t)m * bpe;
            if (bx * 4u >= gw || by * 4u >= gh) {
                memset(dst_blk, 0, bpe);
                continue;
            }
            uint8_t block_px[64];
            for (uint32_t py = 0; py < 4u; ++py) {
                uint32_t sy = by * 4u + py;
                if (sy >= h) sy = h - 1u;
                const uint8_t *srow = rgba + (size_t)sy * w * 4u;
                for (uint32_t px = 0; px < 4u; ++px) {
                    uint32_t sx = bx * 4u + px;
                    if (sx >= w) sx = w - 1u;
                    memcpy(block_px + (py * 4u + px) * 4u, srow + (size_t)sx * 4u, 4u);
                }
            }
            if (opaque) {
                encode_dxt_rgb_block(block_px, 0, dst_blk);
            } else {
                encode_dxt5_alpha_block(block_px, dst_blk);
                encode_dxt_rgb_block(block_px, 1, dst_blk + 8);
            }
        }
    }
    if (out_fmt) *out_fmt = fmt;
    return (int32_t)(64u + payload_len);
}
