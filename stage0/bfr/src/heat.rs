//! Heatmap counters and the trace backend that keeps the original instruction
//! mapping.
//!
//! Heatmap mode skips optimizer passes that change the instruction mapping and
//! interprets folded raw ops directly, expanding Clear/Linear/Even loops in
//! closed form so counts match `--no-fold` byte for byte. Three kinds of data
//! are collected:
//!   code: per-BF-character execution counts (folded runs are expanded using
//!         each op's original weight);
//!   mem:  per-cell access counts for `+ - . , [ ]`;
//!   ptr:  per-address pointer positions after each step (folded moves use a
//!         difference array so a long run is a range add, not a loop).
//!
//! `acc` and `ptr` are growable arrays indexed by absolute tape address with a
//! moving base (`lo`, `cap`); the BMP writer scales counts with a
//! log-normalized warm color ramp, and TSV writers emit raw counts or
//! per-region aggregates. See `README.md` for options and file formats.

use crate::cli::Config;
use crate::io::{InBuf, OutBuf};
use crate::op::*;
use crate::optimizer::classify_trace;
use crate::stats::{RunStats, StopReason};
use crate::syscall::LinuxIo;
use crate::tape::Tape;
use std::fs;
use std::io::Write;

pub struct Heat {
    pub want_code: bool,
    pub want_mem: bool,
    pub want_ptr: bool,
    pub op_exec: Vec<u64>,
    pub op_len: Vec<u32>,
    pub n_cmd: u64,
    pub acc: Vec<u64>,
    pub ptr: Vec<u64>,
    pub pdiff: Vec<u64>,
    pub lo: i64,
    pub cap: usize,
}

impl Heat {
    pub fn new(want_code: bool, want_mem: bool, want_ptr: bool, raw: &[RawOp], n_cmd: u64) -> Heat {
        Heat {
            want_code,
            want_mem,
            want_ptr,
            op_exec: if want_code { vec![0u64; raw.len()] } else { Vec::new() },
            op_len: if want_code { raw.iter().map(|o| o.w).collect() } else { Vec::new() },
            n_cmd,
            acc: Vec::new(),
            ptr: Vec::new(),
            pdiff: Vec::new(),
            lo: 0,
            cap: 0,
        }
    }

    fn ensure_range(&mut self, lo: i64, hi: i64) -> bool {
        if !self.want_mem && !self.want_ptr {
            return true;
        }
        let need_lo;
        let need_hi;
        if self.cap != 0 {
            let cur_lo = self.lo;
            let cur_hi = self.lo + self.cap as i64;
            if lo >= cur_lo && hi < cur_hi {
                return true;
            }
            need_lo = lo.min(cur_lo);
            need_hi = (hi + 1).max(cur_hi);
        } else {
            need_lo = lo.min(0);
            need_hi = (hi + 1).max(1);
        }
        let span = need_hi.saturating_sub(need_lo);
        if span <= 0 || need_lo > need_hi {
            return false;
        }
        let mut newcap = if self.cap == 0 { 4096usize } else { self.cap };
        while (newcap as i64) < span {
            match newcap.checked_mul(2) {
                Some(v) => newcap = v,
                None => return false,
            }
        }
        let new_lo = if self.cap == 0 {
            need_lo
        } else {
            let grow = (newcap - self.cap) as i64;
            let mut nl = self.lo - grow / 2;
            if nl > need_lo {
                nl = need_lo;
            }
            if nl < need_hi - newcap as i64 {
                nl = need_hi - newcap as i64;
            }
            nl
        };
        let n = newcap + 1;
        let mut nacc = if self.want_mem { vec![0u64; n] } else { Vec::new() };
        let mut nptr = if self.want_ptr { vec![0u64; n] } else { Vec::new() };
        let mut npd = if self.want_ptr { vec![0u64; n] } else { Vec::new() };
        if self.cap != 0 {
            let shift = (self.lo - new_lo) as usize;
            let oldn = self.cap + 1;
            if self.want_mem && shift + oldn <= n {
                nacc[shift..shift + oldn].copy_from_slice(&self.acc[..oldn]);
            }
            if self.want_ptr && shift + oldn <= n {
                nptr[shift..shift + oldn].copy_from_slice(&self.ptr[..oldn]);
                npd[shift..shift + oldn].copy_from_slice(&self.pdiff[..oldn]);
            }
        }
        self.acc = nacc;
        self.ptr = nptr;
        self.pdiff = npd;
        self.lo = new_lo;
        self.cap = newcap;
        true
    }

    #[inline]
    fn ensure(&mut self, addr: i64) -> bool {
        if self.want_mem || self.want_ptr {
            self.ensure_range(addr, addr)
        } else {
            true
        }
    }

    #[inline]
    fn touch(&mut self, addr: i64, n: u64) {
        if self.want_mem || self.want_ptr {
            let at = (addr - self.lo) as usize;
            if self.want_mem {
                self.acc[at] = self.acc[at].wrapping_add(n);
            }
            if self.want_ptr {
                self.ptr[at] = self.ptr[at].wrapping_add(n);
            }
        }
    }

    #[inline]
    fn pdiff_range(&mut self, l: i64, r: i64, n: u64) {
        if self.want_ptr && l <= r {
            let li = (l - self.lo) as usize;
            let ri = (r + 1 - self.lo) as usize;
            self.pdiff[li] = self.pdiff[li].wrapping_add(n);
            self.pdiff[ri] = self.pdiff[ri].wrapping_sub(n);
        }
    }

    fn finalize(&mut self) {
        if self.want_ptr && !self.pdiff.is_empty() {
            let mut run = 0u64;
            for i in 0..self.cap {
                run = run.wrapping_add(self.pdiff[i]);
                self.ptr[i] = self.ptr[i].wrapping_add(run);
            }
            self.pdiff.clear();
        }
    }

    /// Closed-form heat counters for linear/clear loops (same counts as op-by-op expansion).
    fn note_transfer(&mut self, open: usize, body: &[(u8, i32, u32)], a: i64, n: u64) {
        if self.want_code {
            if open < self.op_exec.len() {
                self.op_exec[open] += 1;
            }
            for k in 0..body.len() {
                let idx = open + 1 + k;
                if idx < self.op_exec.len() {
                    self.op_exec[idx] += n;
                }
            }
        }
        if !self.want_mem && !self.want_ptr {
            return;
        }
        self.touch(a, 1);
        let mut pos: i64 = 0;
        let blen = body.len();
        for (k, &(kind, val, _w)) in body.iter().enumerate() {
            if k + 1 == blen {
                break;
            }
            if kind == RAW_MOVE {
                let v = val as i64;
                if self.want_ptr && v != 0 {
                    let l = a + pos + if v > 0 { 1 } else { v };
                    let r = a + pos + if v > 0 { v } else { -1 };
                    self.pdiff_range(l, r, n);
                }
                pos += v;
            } else if kind == RAW_ADD {
                let chars = val.unsigned_abs() as u64;
                let at = a + pos;
                self.touch(at, n.wrapping_mul(chars));
            }
        }
        self.touch(a, n);
    }

    pub fn write_outputs(&mut self, cfg: &Config, amin: i64, amax: i64) -> Result<(), String> {
        if let Some(d) = cfg.heat_dir.as_deref() {
            fs::create_dir_all(d).map_err(|e| format!("cannot create heatmap directory '{d}': {e}"))?;
        }
        self.finalize();
        if let Some(p) = cfg.heat_code.as_deref() {
            self.write_bmp_code(p, cfg.heat_width)?;
        }
        if let Some(p) = cfg.heat_mem.as_deref() {
            let cells = self.range_cells(&self.acc, amin, amax);
            write_bmp_cells(p, "memory", &cells, cfg.heat_width)?;
        }
        if let Some(p) = cfg.heat_ptr.as_deref() {
            let cells = self.range_cells(&self.ptr, amin, amax);
            write_bmp_cells(p, "pointer", &cells, cfg.heat_width)?;
        }
        if let Some(p) = cfg.heat_data.as_deref() {
            self.write_data(p, amin, amax)?;
        }
        if let (Some(map), Some(out)) = (cfg.heat_region_map.as_deref(), cfg.heat_region_data.as_deref()) {
            self.write_regions(map, out)?;
        }
        Ok(())
    }

    fn range_cells(&self, arr: &[u64], amin: i64, amax: i64) -> Vec<u64> {
        let mut v = Vec::new();
        if arr.is_empty() {
            return v;
        }
        for addr in amin..=amax {
            let at = addr - self.lo;
            v.push(if at >= 0 && (at as usize) < arr.len() { arr[at as usize] } else { 0 });
        }
        v
    }

    fn write_bmp_code(&self, path: &str, width: usize) -> Result<(), String> {
        let n_cmd = self.n_cmd as usize;
        let cols = effective_cols(n_cmd, width);
        let rows = if n_cmd == 0 { 1 } else { (n_cmd + cols - 1) / cols };
        check_dims(path, "code", n_cmd, cols, rows)?;
        let row_bytes = (cols * 3 + 3) & !3usize;
        let mut vmax = 0u64;
        for &v in &self.op_exec {
            if v > vmax {
                vmax = v;
            }
        }
        let mut f = fs::File::create(path).map_err(|e| format!("cannot create code heatmap '{path}': {e}"))?;
        f.write_all(&bmp_header(cols, rows)).map_err(|e| format!("cannot write BMP header to '{path}': {e}"))?;
        let mut row = vec![0u8; row_bytes];
        let mut k = self.op_exec.len();
        let mut rem: u64 = 0;
        let mut cur: u64 = 0;
        for r in (0..rows).rev() {
            let start = r * cols;
            let mut valid = 0usize;
            if start < n_cmd {
                valid = (n_cmd - start).min(cols);
            }
            row.fill(0);
            for p in (0..valid).rev() {
                while rem == 0 {
                    if k == 0 {
                        return Err("internal code heatmap length mismatch".into());
                    }
                    k -= 1;
                    cur = self.op_exec[k];
                    rem = self.op_len[k] as u64;
                }
                rem -= 1;
                put_pixel(&mut row, p, cur, vmax);
            }
            f.write_all(&row).map_err(|e| format!("cannot write BMP pixels to '{path}': {e}"))?;
        }
        f.flush().map_err(|e| format!("cannot close heatmap file '{path}': {e}"))?;
        Ok(())
    }

    fn write_data(&self, path: &str, amin: i64, amax: i64) -> Result<(), String> {
        let mut f = fs::File::create(path).map_err(|e| format!("cannot create heatmap data '{path}': {e}"))?;
        let mut s = String::new();
        if self.want_code {
            s.push_str("#code\tindex\texec\n");
            let mut idx = 0u64;
            for i in 0..self.op_exec.len() {
                for _ in 0..self.op_len[i] {
                    s.push_str(&format!("{}\t{}\n", idx, self.op_exec[i]));
                    idx += 1;
                }
            }
        }
        if self.want_mem && !self.acc.is_empty() {
            s.push_str("#memory\taddr\taccesses\n");
            for addr in amin..=amax {
                let at = addr - self.lo;
                let v = if at >= 0 && (at as usize) < self.acc.len() { self.acc[at as usize] } else { 0 };
                s.push_str(&format!("{}\t{}\n", addr, v));
            }
        }
        if self.want_ptr && !self.ptr.is_empty() {
            s.push_str("#pointer\taddr\tsteps\n");
            for addr in amin..=amax {
                let at = addr - self.lo;
                let v = if at >= 0 && (at as usize) < self.ptr.len() { self.ptr[at as usize] } else { 0 };
                s.push_str(&format!("{}\t{}\n", addr, v));
            }
        }
        f.write_all(s.as_bytes()).map_err(|e| format!("failed writing heatmap data '{path}': {e}"))?;
        Ok(())
    }

    fn write_regions(&self, map_path: &str, out_path: &str) -> Result<(), String> {
        let text = fs::read_to_string(map_path).map_err(|e| format!("cannot open heatmap region map '{map_path}': {e}"))?;
        let mut segs: Vec<(u64, u64, u32)> = Vec::new();
        let mut prev_end = 0u64;
        let mut max_region = 0u64;
        for (ln, raw) in text.lines().enumerate() {
            let line = raw.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() != 3 {
                return Err(format!("{map_path} line {}: expected 'start end region'", ln + 1));
            }
            let s: u64 = parts[0].parse().map_err(|_| format!("{map_path} line {}: expected 'start end region'", ln + 1))?;
            let e: u64 = parts[1].parse().map_err(|_| format!("{map_path} line {}: expected 'start end region'", ln + 1))?;
            let r: u64 = parts[2].parse().map_err(|_| format!("{map_path} line {}: expected 'start end region'", ln + 1))?;
            if s > e || e > self.n_cmd || r > 0xffff_ffff {
                return Err(format!("{map_path} line {}: range [{s},{e}) or region {r} out of bounds", ln + 1));
            }
            if s != prev_end {
                return Err(format!(
                    "{map_path} line {}: region map must cover [0,{}) exactly (expected start {}, got {})",
                    ln + 1,
                    self.n_cmd,
                    prev_end,
                    s
                ));
            }
            if s == e {
                continue;
            }
            segs.push((s, e, r as u32));
            if r > max_region {
                max_region = r;
            }
            prev_end = e;
        }
        if prev_end != self.n_cmd {
            return Err(format!(
                "{map_path}: region map covers {} of {} BF commands",
                prev_end, self.n_cmd
            ));
        }
        let mut counts = vec![0u64; max_region as usize + 1];
        let mut si = 0usize;
        let mut pos = 0u64;
        let mut total = 0u64;
        for i in 0..self.op_exec.len() {
            let op_len = self.op_len[i] as u64;
            let op_end = pos + op_len;
            let cnt = self.op_exec[i];
            while si < segs.len() && segs[si].1 <= pos {
                si += 1;
            }
            while pos < op_end {
                if si >= segs.len() || segs[si].0 > pos {
                    return Err(format!("internal region map mismatch at BF command {pos}"));
                }
                let upto = op_end.min(segs[si].1);
                let overlap = upto - pos;
                if cnt != 0 {
                    counts[segs[si].2 as usize] += cnt * overlap;
                    total += cnt * overlap;
                }
                pos = upto;
                if pos >= segs[si].1 {
                    si += 1;
                }
            }
        }
        if pos != self.n_cmd {
            return Err(format!(
                "internal region aggregation covered {} of {} BF commands",
                pos, self.n_cmd
            ));
        }
        let mut s = String::from("#region\tid\texec\n");
        for (i, c) in counts.iter().enumerate() {
            s.push_str(&format!("{}\t{}\n", i, c));
        }
        s.push_str(&format!("#total\t{}\n", total));
        fs::write(out_path, s).map_err(|e| format!("failed writing region heat data '{out_path}': {e}"))?;
        Ok(())
    }
}

fn effective_cols(n: usize, cols: usize) -> usize {
    if cols != 0 {
        return cols;
    }
    if n <= 1 {
        return 1;
    }
    let mut x = n;
    let mut y = (x + 1) / 2;
    while y < x {
        x = y;
        y = (x + n / x) / 2;
    }
    if (x as u64) * (x as u64) < n as u64 {
        x += 1;
    }
    x
}

fn check_dims(path: &str, what: &str, n: usize, cols: usize, rows: usize) -> Result<(), String> {
    if cols == 0 {
        return Err("invalid heatmap width 0".into());
    }
    if cols > i32::MAX as usize || rows > i32::MAX as usize {
        return Err(format!("{what} heatmap {path} too large ({n} cells)"));
    }
    let row_bytes = (cols * 3 + 3) & !3usize;
    let total = row_bytes as u64 * rows as u64 + 54;
    if total > 0xffff_ffff {
        return Err(format!(
            "{what} heatmap {path} exceeds 24-bit BMP size limit ({n} cells; reduce --heatmap-width or data size)"
        ));
    }
    Ok(())
}

fn bmp_header(w: usize, h: usize) -> [u8; 54] {
    let row_bytes = ((w * 3 + 3) & !3) as u32;
    let img_bytes = row_bytes * h as u32;
    let file_bytes = 54u32 + img_bytes;
    let mut hd = [0u8; 54];
    hd[0] = b'B';
    hd[1] = b'M';
    hd[2..6].copy_from_slice(&file_bytes.to_le_bytes());
    hd[10] = 54;
    hd[14] = 40;
    hd[18..22].copy_from_slice(&(w as i32).to_le_bytes());
    hd[22..26].copy_from_slice(&(h as i32).to_le_bytes());
    hd[26] = 1;
    hd[28] = 24;
    hd[34..38].copy_from_slice(&img_bytes.to_le_bytes());
    hd
}

fn log_q16(v: u64) -> u32 {
    if v == 0 {
        return 0;
    }
    if v == u64::MAX {
        return 64 << 16;
    }
    let x = v + 1;
    let e = 63 - x.leading_zeros();
    let base = 1u64 << e;
    let frac = if e >= 16 {
        ((x - base) >> (e - 16)) & 0xffff
    } else {
        ((x - base) << (16 - e)) & 0xffff
    };
    (e << 16) | frac as u32
}

fn intensity(v: u64, vmax: u64) -> u32 {
    if v == 0 || vmax == 0 {
        return 0;
    }
    let lv = log_q16(v);
    let lm = log_q16(vmax);
    if lm == 0 || lv >= lm {
        return 1024;
    }
    (((lv as u64) * 1024 + (lm as u64) / 2) / lm as u64) as u32
}

fn color(t: u32) -> (u8, u8, u8) {
    const STOPS: [i32; 6] = [0, 205, 410, 614, 819, 1024];
    const CR: [i32; 6] = [0, 48, 158, 230, 255, 255];
    const CG: [i32; 6] = [0, 10, 10, 60, 178, 255];
    const CB: [i32; 6] = [0, 110, 150, 30, 0, 225];
    let tt = t.min(1024) as i32;
    for i in 0..5 {
        if tt <= STOPS[i + 1] {
            let span = STOPS[i + 1] - STOPS[i];
            let d = tt - STOPS[i];
            let r = (CR[i] + (CR[i + 1] - CR[i]) * d / span) as u8;
            let g = (CG[i] + (CG[i + 1] - CG[i]) * d / span) as u8;
            let b = (CB[i] + (CB[i + 1] - CB[i]) * d / span) as u8;
            return (r, g, b);
        }
    }
    (255, 255, 225)
}

fn put_pixel(row: &mut [u8], col: usize, v: u64, vmax: u64) {
    let (r, g, b) = color(intensity(v, vmax));
    row[col * 3] = b;
    row[col * 3 + 1] = g;
    row[col * 3 + 2] = r;
}

fn write_bmp_cells(path: &str, what: &str, cells: &[u64], width: usize) -> Result<(), String> {
    let n = cells.len();
    let cols = effective_cols(n, width);
    let rows = if n == 0 { 1 } else { (n + cols - 1) / cols };
    check_dims(path, what, n, cols, rows)?;
    let row_bytes = (cols * 3 + 3) & !3usize;
    let mut vmax = 0u64;
    for &v in cells {
        if v > vmax {
            vmax = v;
        }
    }
    let mut f = fs::File::create(path).map_err(|e| format!("cannot create {what} heatmap '{path}': {e}"))?;
    f.write_all(&bmp_header(cols, rows)).map_err(|e| format!("cannot write BMP header to '{path}': {e}"))?;
    let mut row = vec![0u8; row_bytes];
    for r in (0..rows).rev() {
        let base = r * cols;
        row.fill(0);
        for c in 0..cols {
            let idx = base + c;
            put_pixel(&mut row, c, if idx < n { cells[idx] } else { 0 }, vmax);
        }
        f.write_all(&row).map_err(|e| format!("cannot write BMP pixels to '{path}': {e}"))?;
    }
    f.flush().map_err(|e| format!("cannot close heatmap file '{path}': {e}"))?;
    Ok(())
}

pub fn run_trace(
    raw: &mut Vec<RawOp>,
    info: &ParseInfo,
    cfg: &Config,
    tape: &mut Tape,
    out: &mut OutBuf,
    input: &mut InBuf,
    sys: &mut Option<LinuxIo>,
    heat: &mut Heat,
) -> RunStats {
    let mut stats = RunStats {
        program_ops: raw.len(),
        optimized_ops: raw.len(),
        program_cmds: info.n_cmd,
        max_depth: info.max_depth,
        backend: "trace",
        ..RunStats::default()
    };
    let t0 = std::time::Instant::now();
    let linear = classify_trace(raw);
    let limit = if cfg.max_steps == 0 { u64::MAX } else { cfg.max_steps };
    let nops = raw.len();
    let mut pc = 0usize;
    let mut a: i64 = 0;
    let mut steps: u64 = 0;
    let mut dispatched: u64 = 0;
    let mut min_addr: i64 = 0;
    let mut max_addr: i64 = 0;
    let mut stop = StopReason::Normal;
    let mut tape_err: Option<(usize, i64)> = None;
    let mut heat_err = false;
    let mut cap = tape.cap as isize;
    let mut base_off = tape.base_off as i64;
    let mut mem = tape.mem.as_mut_ptr();

    if !heat.ensure(0) {
        heat_err = true;
    }

    macro_rules! grow_tape {
        ($lo:expr, $hi:expr) => {{
            match tape.grow_for_range($lo, $hi) {
                Some(shift) => {
                    mem = tape.mem.as_mut_ptr();
                    cap = tape.cap as isize;
                    base_off = tape.base_off as i64;
                    let _ = shift;
                    if !heat.ensure_range($lo, $hi) {
                        heat_err = true;
                        break;
                    }
                }
                None => {
                    tape_err = Some((pc, if $lo < 0 { $lo } else { $hi }));
                    stop = StopReason::Tape;
                    break;
                }
            }
        }};
    }

    'outer: while pc < nops {
        if heat_err {
            stop = StopReason::Other;
            break;
        }
        let op = raw[pc];
        dispatched += 1;
        match op.kind {
            RAW_ADD => {
                let cnt = op.val.unsigned_abs() as u64;
                let idx = a + base_off;
                if idx < 0 || idx >= cap as i64 {
                    grow_tape!(a, a);
                }
                unsafe {
                    let cell = mem.offset(idx as isize);
                    *cell = (*cell).wrapping_add(op.val as u8);
                }
                steps = steps.saturating_add(cnt);
                if heat.want_code {
                    heat.op_exec[pc] += 1;
                }
                heat.touch(a, cnt);
                if a < min_addr {
                    min_addr = a;
                }
                if a > max_addr {
                    max_addr = a;
                }
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            RAW_MOVE => {
                let na = a + op.val as i64;
                let cnt = op.val.unsigned_abs() as u64;
                if na < 0 && !cfg.allow_negative {
                    tape_err = Some((pc, na));
                    stop = StopReason::Tape;
                    break;
                }
                let nidx = na + base_off;
                if nidx < 0 || nidx >= cap as i64 {
                    grow_tape!(na, na);
                } else if !heat.ensure(na) {
                    heat_err = true;
                    continue 'outer;
                }
                if heat.want_code {
                    heat.op_exec[pc] += 1;
                }
                if na != a {
                    let l = if na > a { a + 1 } else { na };
                    let r = if na > a { na } else { a - 1 };
                    heat.pdiff_range(l, r, 1);
                }
                a = na;
                if a < min_addr {
                    min_addr = a;
                }
                if a > max_addr {
                    max_addr = a;
                }
                steps = steps.saturating_add(cnt);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            RAW_OUT => {
                let idx = a + base_off;
                if idx < 0 || idx >= cap as i64 {
                    grow_tape!(a, a);
                }
                let b = unsafe { *mem.offset(idx as isize) };
                let res = match sys {
                    Some(ls) => ls.out_byte(out, input, b),
                    None => out.push_byte(b),
                };
                if res.is_err() {
                    stop = StopReason::Io;
                    break;
                }
                if heat.want_code {
                    heat.op_exec[pc] += 1;
                }
                heat.touch(a, 1);
                steps = steps.saturating_add(1);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                if let Some(ls) = sys.as_ref() {
                    if ls.exited {
                        stats.guest_exited = true;
                        stats.guest_status = ls.exit_status;
                        stop = StopReason::Normal;
                        break;
                    }
                }
                pc += 1;
            }
            RAW_IN => {
                let idx = a + base_off;
                if idx < 0 || idx >= cap as i64 {
                    grow_tape!(a, a);
                }
                let _ = out.flush_buf();
                let b = if let Some(ls) = sys.as_mut() {
                    if let Some(r) = ls.take_reply() {
                        r
                    } else {
                        let c = input.getc();
                        if c < 0 { 0 } else { c as u8 }
                    }
                } else {
                    let c = input.getc();
                    if c < 0 { 0 } else { c as u8 }
                };
                unsafe {
                    *mem.offset(idx as isize) = b;
                }
                if heat.want_code {
                    heat.op_exec[pc] += 1;
                }
                heat.touch(a, 1);
                steps = steps.saturating_add(1);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                pc += 1;
            }
            RAW_JZ => {
                let idx = a + base_off;
                if idx < 0 || idx >= cap as i64 {
                    grow_tape!(a, a);
                }
                let x = unsafe { *mem.offset(idx as isize) };
                let mut fast = false;
                if x != 0 && matches!(op.kind2, LOOP_CLEAR | LOOP_LINEAR | LOOP_EVEN) {
                    let info_idx = (op.aux & !RAW_ALWAYS) as usize;
                    let exit = op.val as usize;
                    let count = exit - pc;
                    if op.kind2 == LOOP_CLEAR {
                        let iter_w = raw[pc + 1].w as u64 + raw[pc + 2].w as u64;
                        let n = x as u64;
                        let cost = op.w as u64 + n * iter_w;
                        if steps.saturating_add(cost) <= limit {
                            if !heat.ensure_range(a, a) {
                                heat_err = true;
                                continue 'outer;
                            }
                            let body = [(RAW_ADD, -1i32, raw[pc + 1].w), (RAW_JNZ, 0i32, raw[pc + 2].w)];
                            heat.note_transfer(pc, &body, a, n);
                            unsafe {
                                *mem.offset(idx as isize) = 0;
                            }
                            steps += cost;
                            pc = exit;
                            fast = true;
                        }
                    } else if info_idx < linear.len() {
                        let info = &linear[info_idx];
                        let n: u8 = if info.even {
                            if x % info.divisor != 0 {
                                0
                            } else {
                                ((x / info.divisor).wrapping_mul(info.factor)) & (255 / info.divisor)
                            }
                        } else {
                            x.wrapping_mul(info.factor)
                        };
                        if n != 0 {
                            let cost = op.w as u64 + n as u64 * info.iter_weight;
                            if steps.saturating_add(cost) <= limit {
                                let lo_addr = a + info.low as i64;
                                let hi_addr = a + info.high as i64;
                                let lo_idx = lo_addr + base_off;
                                let hi_idx = hi_addr + base_off;
                                if lo_idx < 0 || hi_idx >= cap as i64 {
                                    grow_tape!(lo_addr, hi_addr);
                                } else if !heat.ensure_range(lo_addr, hi_addr) {
                                    heat_err = true;
                                    continue 'outer;
                                }
                                heat.note_transfer(pc, &info.body, a, n as u64);
                                unsafe {
                                    for &(toff, td) in &info.targets {
                                        let ti = (idx + toff as i64) as isize;
                                        let c = mem.offset(ti);
                                        *c = (*c).wrapping_add((n as i32).wrapping_mul(td) as u8);
                                    }
                                    *mem.offset(idx as isize) = 0;
                                }
                                if lo_addr < min_addr {
                                    min_addr = lo_addr;
                                }
                                if hi_addr > max_addr {
                                    max_addr = hi_addr;
                                }
                                steps += cost;
                                pc = exit;
                                fast = true;
                            }
                        }
                    }
                    let _ = count;
                }
                if !fast {
                    if heat.want_code {
                        heat.op_exec[pc] += 1;
                    }
                    heat.touch(a, 1);
                    if a < min_addr {
                        min_addr = a;
                    }
                    if a > max_addr {
                        max_addr = a;
                    }
                    steps = steps.saturating_add(1);
                    if steps > limit {
                        steps = limit;
                        stop = StopReason::Limit;
                        break;
                    }
                    if x == 0 {
                        pc = op.val as usize;
                    } else {
                        pc += 1;
                    }
                }
            }
            RAW_JNZ => {
                let idx = a + base_off;
                if idx < 0 || idx >= cap as i64 {
                    grow_tape!(a, a);
                }
                let x = unsafe { *mem.offset(idx as isize) };
                if heat.want_code {
                    heat.op_exec[pc] += 1;
                }
                heat.touch(a, 1);
                if a < min_addr {
                    min_addr = a;
                }
                if a > max_addr {
                    max_addr = a;
                }
                steps = steps.saturating_add(1);
                if steps > limit {
                    steps = limit;
                    stop = StopReason::Limit;
                    break;
                }
                if x != 0 {
                    pc = op.val as usize;
                } else {
                    pc += 1;
                }
            }
            _ => {
                pc += 1;
            }
        }
    }

    if let Some((opc, addr)) = tape_err {
        if addr < 0 {
            eprintln!("[bfr] error: data pointer moved below address 0 (address {addr}, op #{opc})");
        } else {
            eprintln!(
                "[bfr] error: data pointer out of tape bounds (address {addr}, op #{opc}, --max-tape {})",
                cfg.max_tape
            );
        }
    }
    if heat_err {
        eprintln!("[bfr] error: heatmap allocation failed");
    }
    if let Some(ls) = sys.as_ref() {
        if ls.exited {
            stats.guest_exited = true;
            stats.guest_status = ls.exit_status;
        }
    }
    tape.min_addr = min_addr;
    tape.max_addr = max_addr;
    stats.steps = steps;
    stats.dispatched = dispatched;
    stats.min_addr = min_addr;
    stats.max_addr = max_addr;
    stats.tape_cap = tape.cap;
    stats.stop = stop;
    stats.run_seconds = t0.elapsed().as_secs_f64();
    stats
}
