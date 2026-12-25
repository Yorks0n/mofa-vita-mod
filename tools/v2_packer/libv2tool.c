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
