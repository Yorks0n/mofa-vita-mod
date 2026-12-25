//! Universal offline `KCOV` binary coverage & opaque-mask table (`kcov.bin`).
//!
//! Eliminates hardcoded SHA-256 whitelists so 100% of BC3 textures gain exact
//! 16x16 sparse alpha support rectangles and maximal opaque inner rectangles.
//!
//! Layout (`KCOV` v1, may be wrapped in `NXZ4`/`NXZS`):
//! - magic: `b"KCOV"` (4B), version: `u32` (1), entry_count: `u32`, rect_count: `u32`
//! - entries (`entry_count * 24` bytes, sorted by `(archive_id, entry_index)`):
//!   - `archive_id: u16` (0 = jallpac, 1 = jallpachd)
//!   - `kind: u16` (1 = sparse alpha rects, 2 = opaque mask rect, 3 = both)
//!   - `entry_index: u32`
//!   - `physical_w: u16`, `physical_h: u16`
//!   - `rect_start: u32`, `rect_len: u16`, `opaque_x0: u16`, `opaque_y0: u16`, `opaque_x1: u16`, `opaque_y1: u16`
//!     Wait: 2+2+4+2+2+4+2+2+2+2+2 = 26 -> pad to 28B for alignment!
//! - rects (`rect_count * 8` bytes): `[u16; 4]` = `[x0, y0, x1, y1]`

use anyhow::{Context, Result, ensure};
use std::sync::OnceLock;

pub const MAGIC: &[u8; 4] = b"KCOV";
pub const ENTRY_BYTES: usize = 28;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct KcovEntry {
    pub archive_id: u16,
    pub kind: u16,
    pub entry_index: u32,
    pub physical: [u32; 2],
    pub rect_start: u32,
    pub rect_len: u16,
    pub opaque_rect: [u32; 4],
}

pub struct KcovTable {
    entries: Vec<KcovEntry>,
    rects: Vec<[u16; 4]>,
}

static GLOBAL_KCOV: OnceLock<KcovTable> = OnceLock::new();

impl KcovTable {
    pub fn parse(raw: &[u8]) -> Result<Self> {
        let owned;
        let data = if super::nx::kind(raw).is_some() {
            owned = super::nx::decompress_bounded(raw, 16 * 1024 * 1024)?;
            owned.as_slice()
        } else {
            raw
        };
        ensure!(data.len() >= 16 && &data[..4] == MAGIC, "not a KCOV table");
        let w = |o: usize| u32::from_le_bytes(data[o..o + 4].try_into().unwrap());
        let h = |o: usize| u16::from_le_bytes(data[o..o + 2].try_into().unwrap());
        ensure!(w(4) == 1, "unsupported KCOV version");
        let entry_count = w(8) as usize;
        let rect_count = w(12) as usize;
        let entries_bytes = entry_count.checked_mul(ENTRY_BYTES).context("KCOV entries overflow")?;
        let rects_bytes = rect_count.checked_mul(8).context("KCOV rects overflow")?;
        let total = 16usize.checked_add(entries_bytes).and_then(|v| v.checked_add(rects_bytes)).context("KCOV size overflow")?;
        ensure!(data.len() == total, "KCOV length mismatch: got {}, expected {total}", data.len());

        let mut entries = Vec::with_capacity(entry_count);
        for i in 0..entry_count {
            let o = 16 + i * ENTRY_BYTES;
            let e = KcovEntry {
                archive_id: h(o),
                kind: h(o + 2),
                entry_index: w(o + 4),
                physical: [u32::from(h(o + 8)), u32::from(h(o + 10))],
                rect_start: w(o + 12),
                rect_len: h(o + 16),
                opaque_rect: [
                    u32::from(h(o + 18)),
                    u32::from(h(o + 20)),
                    u32::from(h(o + 22)),
                    u32::from(h(o + 24)),
                ],
            };
            let rend = (e.rect_start as usize).checked_add(e.rect_len as usize).context("KCOV rect range overflow")?;
            ensure!(rend <= rect_count, "KCOV rect slice out of bounds");
            entries.push(e);
        }
        let rect_base = 16 + entries_bytes;
        let mut rects = Vec::with_capacity(rect_count);
        for i in 0..rect_count {
            let o = rect_base + i * 8;
            rects.push([h(o), h(o + 2), h(o + 4), h(o + 6)]);
        }
        Ok(Self { entries, rects })
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn lookup(&self, archive: &str, entry_index: usize) -> Option<(KcovEntry, &[[u16; 4]])> {
        let aid = match archive {
            "jallpac" => 0u16,
            "jallpachd" => 1u16,
            "allpacml" => 2u16,
            "allpachdml" => 3u16,
            _ => return None,
        };
        let key = (aid, entry_index as u32);
        let idx = self.entries.binary_search_by_key(&key, |e| (e.archive_id, e.entry_index)).ok()?;
        let e = self.entries[idx];
        let start = e.rect_start as usize;
        let end = start + e.rect_len as usize;
        Some((e, &self.rects[start..end]))
    }
}

pub fn install_global(table: KcovTable) {
    let _ = GLOBAL_KCOV.set(table);
}

pub fn global() -> Option<&'static KcovTable> {
    GLOBAL_KCOV.get()
}
