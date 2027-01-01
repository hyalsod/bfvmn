//! Static region selection for large programs.
//!
//! Partition the entire IR before spending the code budget. Both ends of a
//! back edge are useful even when the loop is too large for one region.
//! Rank those regions first, then the interior of loops, then straight-line
//! code. This also covers classified loops without explicit branches.
//! Only the emitted bytes (including entry metadata) count against the cap.
//! A missing entry, including an uncompiled region, resumes in the interpreter.

use super::*;
use std::cmp::Reverse;

pub(super) const BUDGET: usize = 48 * 1024 * 1024;
const WINDOW: usize = 2048;

#[derive(Default, Clone)]
struct Candidate {
    longest: usize,
    edges: usize,
    work: usize,
    depth_delta: i64,
    depth: i64,
}

fn candidates(ops: &[Op]) -> Vec<usize> {
    let mut windows = vec![Candidate::default(); ops.len().div_ceil(WINDOW)];
    for (pc, op) in ops.iter().enumerate() {
        let i = pc / WINDOW;
        match op.tag {
            OP_JNZ | OP_CACHE_JNZ if (op.b as usize) <= pc => {
                let target = op.b as usize;
                let first = target / WINDOW;
                for index in [first, i] {
                    windows[index].longest = windows[index].longest.max(pc - target + 1);
                    windows[index].edges += 1;
                }
                windows[first].depth_delta += 1;
                windows[i].depth_delta -= 1;
            }
            OP_WALK | OP_SCAN | OP_BYTE | OP_LINEAR => windows[i].work += 1,
            _ => {}
        }
    }
    let mut depth = 0;
    for w in &mut windows {
        w.depth = depth;
        depth += w.depth_delta;
    }
    let mut order: Vec<_> = (0..windows.len()).collect();
    order.sort_by_key(|&i| {
        let w = &windows[i];
        Reverse((w.longest, w.edges, w.depth, w.work))
    });
    order
}

pub(super) fn compile_regions(
    prog: &Program,
    budget: usize,
    verbose: bool,
) -> (Vec<u8>, Vec<NativeRegion>, usize) {
    let mut blob = Vec::new();
    let mut regions = Vec::new();
    let mut covered = 0;
    for i in candidates(&prog.ops) {
        let start = i * WINDOW;
        let end = (start + WINDOW).min(prog.ops.len());
        // Even a completely fused window needs a bitmap and one offset.
        if budget - blob.len() <= (end - start).div_ceil(8) + 4 {
            continue;
        }
        let Some(code) = compile_range(prog, start, end, true, false) else {
            continue;
        };
        if code.len() > budget - blob.len() {
            continue;
        }
        let offset = blob.len();
        blob.extend_from_slice(&code);
        regions.push(NativeRegion { start, end, offset });
        covered += end - start;
        if verbose {
            eprintln!(
                "[bfr] native: region {start}..{end} ops={} code_bytes={}",
                end - start,
                code.len()
            );
        }
    }
    (blob, regions, covered)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn program(windows: usize) -> Program {
        let mut prog =
            crate::optimizer::build_program(Vec::new(), ParseInfo::default(), true, false);
        prog.ops = (0..windows * WINDOW)
            .map(|i| Op::new(OP_CLEAR, (i % WINDOW) as i32, 0, 1))
            .collect();
        prog
    }

    #[test]
    fn fused_windows_spend_emitted_bytes() {
        let prog = program(8);
        let size = compile_range(&prog, 0, WINDOW, true, false).unwrap().len();
        let budget = size * 8;
        assert!(estimate_range(&prog, 0, WINDOW, prog.ops.len()).unwrap() > budget as u64);
        let (code, regions, covered) = compile_regions(&prog, budget, false);
        assert_eq!(code.len(), budget);
        assert_eq!(regions.len(), 8);
        assert_eq!(covered, prog.ops.len());
    }

    #[test]
    fn late_nested_loop_outranks_cold_prefix() {
        let mut prog = program(12);
        let start = 9 * WINDOW;
        let end = prog.ops.len();
        for (left, right) in [(start, end - 1), (start + 3, start + WINDOW + 2)] {
            prog.ops[left] = Op::new(OP_JZ, 0, (right + 1) as i32, 1);
            prog.ops[right] = Op::new(OP_JNZ, 0, (left + 1) as i32, 1);
        }
        let budget = (9..12)
            .map(|i| {
                compile_range(&prog, i * WINDOW, (i + 1) * WINDOW, true, false)
                    .unwrap()
                    .len()
            })
            .sum();
        let (code, regions, covered) = compile_regions(&prog, budget, false);
        assert_eq!(code.len(), budget);
        assert_eq!(covered, 3 * WINDOW);
        assert!(regions.iter().all(|r| r.start >= start));
    }

    #[test]
    fn smaller_candidate_can_fill_a_gap() {
        let mut prog = program(2);
        prog.ops[..WINDOW].fill(Op::new(OP_OUT, 0, 0, 1));
        let budget = compile_range(&prog, WINDOW, 2 * WINDOW, true, false)
            .unwrap()
            .len();
        let (_, regions, covered) = compile_regions(&prog, budget, false);
        assert_eq!(covered, WINDOW);
        assert_eq!(regions[0].start, WINDOW);
    }
}
