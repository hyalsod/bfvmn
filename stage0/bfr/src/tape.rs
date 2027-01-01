//! Growable bidirectional tape.
//!
//! The buffer starts at 64 KiB (or `max_tape` if smaller) and grows
//! geometrically when the pointer moves outside the current window.
//! `max_cap` enforces `--max-tape` (0 = unlimited); negative addresses are
//! rejected unless `--allow-negative` is set. In negative-address mode the
//! origin sits at `base_off = cap / 2`, so both directions can grow; on grow
//! the buffer is re-centered and `grow_for_range` returns the index shift the
//! caller must add to existing indices.

use std::fs::File;
use std::io::Write;

pub struct Tape {
    pub mem: Vec<u8>,
    pub base_off: isize, // buffer index corresponding to address 0
    pub cap: usize,
    pub max_cap: usize, // 0 = unlimited
    pub allow_negative: bool,
    pub min_addr: i64,
    pub max_addr: i64,
}

impl Tape {
    pub fn new(max_tape: usize, allow_negative: bool) -> Tape {
        // Start small and grow on demand; this keeps process
        // startup cheap for the common case of a few KiB of tape.
        let mut cap = if max_tape == 0 {
            65536
        } else {
            max_tape.min(65536)
        };
        if cap < 256 {
            cap = cap.max(1);
        }
        let base_off = if allow_negative { cap / 2 } else { 0 };
        Tape {
            mem: vec![0u8; cap],
            base_off: base_off as isize,
            cap,
            max_cap: max_tape,
            allow_negative,
            min_addr: 0,
            max_addr: 0,
        }
    }

    #[inline(always)]
    pub fn addr_to_index(&self, addr: i64) -> Option<usize> {
        let idx = addr + self.base_off as i64;
        if idx >= 0 && idx < self.cap as i64 {
            Some(idx as usize)
        } else {
            None
        }
    }

    /// Grow the tape so addresses in [addr_lo, addr_hi] fit. Returns the shift
    /// that must be added to existing buffer indices (nonzero only when
    /// negative addresses are allowed and the origin is re-centered).
    pub fn grow_for_range(&mut self, addr_lo: i64, addr_hi: i64) -> Option<isize> {
        let max = if self.max_cap == 0 {
            usize::MAX / 4
        } else {
            self.max_cap
        };
        let needed = if self.allow_negative {
            let m = addr_lo.unsigned_abs().max(addr_hi.unsigned_abs());
            let n = (m as u128) * 2 + 2;
            if n > max as u128 {
                return None;
            }
            n as usize
        } else {
            if addr_lo < 0 || addr_hi < 0 {
                return None;
            }
            let n = addr_hi as u128 + 1;
            if n > max as u128 {
                return None;
            }
            n as usize
        };
        if needed <= self.cap {
            return Some(0);
        }
        let mut new_cap = self.cap.saturating_mul(2).max(needed).max(65536);
        if new_cap > max {
            new_cap = max;
        }
        if new_cap < needed {
            return None;
        }
        let old_base = self.base_off;
        let new_base = if self.allow_negative {
            (new_cap / 2) as isize
        } else {
            0
        };
        let shift = new_base - old_base;
        let mut new_mem = vec![0u8; new_cap];
        if self.allow_negative {
            // The old buffer already contains the cells left of its origin.
            // Align both origins even when max_cap prevents a full doubling.
            let start = shift as usize;
            new_mem[start..start + self.cap].copy_from_slice(&self.mem[..self.cap]);
        } else {
            new_mem[..self.cap].copy_from_slice(&self.mem[..self.cap]);
        }
        self.mem = new_mem;
        self.cap = new_cap;
        self.base_off = new_base;
        Some(shift)
    }

    pub fn dump(&self, path: &str) -> Result<(), String> {
        let amin = self.min_addr.max(-(self.base_off as i64));
        let amax = self.max_addr.min(self.cap as i64 - self.base_off as i64 - 1);
        if amax < amin {
            return Ok(());
        }
        let mut f =
            File::create(path).map_err(|e| format!("cannot open --dump-tape file '{path}': {e}"))?;
        let start = self.addr_to_index(amin).unwrap();
        let end = self.addr_to_index(amax).unwrap() + 1;
        f.write_all(&self.mem[start..end])
            .map_err(|e| format!("write failed for --dump-tape '{path}': {e}"))?;
        Ok(())
    }
}
