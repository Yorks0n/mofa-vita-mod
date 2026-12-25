//! `KDP1` sparse 4x4 DXT block delta patch format.
//!
//! Layout:
//! - magic: `b"KDP1"` (4B)
//! - base_index: `u32` (archive entry index of the reference texture)
//! - mode: `u8` (1 = DXT1 8B/block, 2 = DXT5 16B/block)
//! - header_len: `u16` (length of KIMG+GXT header copied verbatim)
//! - reserved: `u8`
//! - nblocks: `u32` (number of 4x4 blocks)
//! - header: `[u8; header_len]`
//! - mask: `[u8; (nblocks + 7) / 8]` (1 bit per block; 1 = patched)
//! - field-planar changed blocks:
//!   - mode 1: `[ep: 4B * changed][ix: 4B * changed]`
//!   - mode 2: `[aep: 2B * changed][aix: 6B * changed][cep: 4B * changed][cix: 4B * changed]`

use anyhow::{Context, Result, ensure};

pub const MAGIC: &[u8; 4] = b"KDP1";
pub const HEADER_PREFIX_LEN: usize = 16;

pub fn is_kdp1(data: &[u8]) -> bool {
    data.len() >= HEADER_PREFIX_LEN && &data[..4] == MAGIC
}

pub fn base_index(data: &[u8]) -> Result<usize> {
    ensure!(is_kdp1(data), "not a KDP1 patch");
    Ok(u32::from_le_bytes(data[4..8].try_into().unwrap()) as usize)
}

/// Apply a `KDP1` sparse block patch onto `base` bytes, returning the bit-exact target KIMG+GXT.
pub fn apply(base: &[u8], patch: &[u8]) -> Result<Vec<u8>> {
    ensure!(is_kdp1(patch), "not a KDP1 patch");
    let mode = patch[8];
    let header_len = u16::from_le_bytes(patch[9..11].try_into().unwrap()) as usize;
    let nblocks = u32::from_le_bytes(patch[12..16].try_into().unwrap()) as usize;
    let bsz = match mode {
        1 => 8usize,
        2 => 16usize,
        _ => anyhow::bail!("unsupported KDP1 mode {mode}"),
    };
    let expected_len = header_len
        .checked_add(nblocks.checked_mul(bsz).context("KDP1 size overflow")?)
        .context("KDP1 size overflow")?;
    ensure!(
        base.len() == expected_len,
        "KDP1 base length mismatch: base={}, expected={expected_len}",
        base.len()
    );
    let mask_len = nblocks.div_ceil(8);
    let mut p = HEADER_PREFIX_LEN;
    let hdr = patch.get(p..p + header_len).context("truncated KDP1 header")?;
    p += header_len;
    let mask = patch.get(p..p + mask_len).context("truncated KDP1 mask")?;
    p += mask_len;

    let mut changed = 0usize;
    for &b in mask {
        changed += b.count_ones() as usize;
    }
    let payload_len = changed.checked_mul(bsz).context("KDP1 payload overflow")?;
    let payload = patch.get(p..p + payload_len).context("truncated KDP1 payload")?;
    ensure!(p + payload_len == patch.len(), "trailing bytes in KDP1 patch");

    let mut out = Vec::new();
    out.try_reserve_exact(expected_len).context("allocating KDP1 output")?;
    out.extend_from_slice(base);
    out[..header_len].copy_from_slice(hdr);

    if mode == 1 {
        let ep = &payload[..changed * 4];
        let ix = &payload[changed * 4..];
        let mut ci = 0usize;
        for (byte_i, &m) in mask.iter().enumerate() {
            if m == 0 { continue; }
            let mut bits = m;
            while bits != 0 {
                let tz = bits.trailing_zeros() as usize;
                bits &= bits - 1;
                let k = byte_i * 8 + tz;
                if k >= nblocks { break; }
                let o = header_len + k * 8;
                out[o..o + 4].copy_from_slice(&ep[ci * 4..ci * 4 + 4]);
                out[o + 4..o + 8].copy_from_slice(&ix[ci * 4..ci * 4 + 4]);
                ci += 1;
            }
        }
    } else {
        let p1 = changed * 2;
        let p2 = p1 + changed * 6;
        let p3 = p2 + changed * 4;
        let aep = &payload[..p1];
        let aix = &payload[p1..p2];
        let cep = &payload[p2..p3];
        let cix = &payload[p3..];
        let mut ci = 0usize;
        for (byte_i, &m) in mask.iter().enumerate() {
            if m == 0 { continue; }
            let mut bits = m;
            while bits != 0 {
                let tz = bits.trailing_zeros() as usize;
                bits &= bits - 1;
                let k = byte_i * 8 + tz;
                if k >= nblocks { break; }
                let o = header_len + k * 16;
                out[o..o + 2].copy_from_slice(&aep[ci * 2..ci * 2 + 2]);
                out[o + 2..o + 8].copy_from_slice(&aix[ci * 6..ci * 6 + 6]);
                out[o + 8..o + 12].copy_from_slice(&cep[ci * 4..ci * 4 + 4]);
                out[o + 12..o + 16].copy_from_slice(&cix[ci * 4..ci * 4 + 4]);
                ci += 1;
            }
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn kdp1_dxt5_roundtrip_bit_exact() {
        let hdr_len = 96usize;
        let nblocks = 16usize;
        let base = vec![0xAAu8; hdr_len + nblocks * 16];
        let mut target = base.clone();
        target[0..4].copy_from_slice(b"KIMG");
        // Modify blocks 2, 7, 13
        for &b in &[2usize, 7, 13] {
            for j in 0..16 {
                target[hdr_len + b * 16 + j] = (b * 17 + j) as u8;
            }
        }
        let mut mask = vec![0u8; 2];
        let (mut aep, mut aix, mut cep, mut cix) = (Vec::new(), Vec::new(), Vec::new(), Vec::new());
        for &b in &[2usize, 7, 13] {
            mask[b / 8] |= 1 << (b % 8);
            let blk = &target[hdr_len + b * 16..hdr_len + (b + 1) * 16];
            aep.extend_from_slice(&blk[0..2]);
            aix.extend_from_slice(&blk[2..8]);
            cep.extend_from_slice(&blk[8..12]);
            cix.extend_from_slice(&blk[12..16]);
        }
        let mut patch = Vec::new();
        patch.extend_from_slice(MAGIC);
        patch.extend_from_slice(&42u32.to_le_bytes());
        patch.push(2);
        patch.extend_from_slice(&(hdr_len as u16).to_le_bytes());
        patch.push(0);
        patch.extend_from_slice(&(nblocks as u32).to_le_bytes());
        patch.extend_from_slice(&target[..hdr_len]);
        patch.extend_from_slice(&mask);
        patch.extend_from_slice(&aep);
        patch.extend_from_slice(&aix);
        patch.extend_from_slice(&cep);
        patch.extend_from_slice(&cix);

        assert_eq!(base_index(&patch).unwrap(), 42);
        let decoded = apply(&base, &patch).unwrap();
        assert_eq!(decoded, target);
    }
}
