//! Intermediate representation shared by the parser, optimizer and backends.

pub const RAW_ADD: u8 = 0;
pub const RAW_MOVE: u8 = 1;
pub const RAW_OUT: u8 = 2;
pub const RAW_IN: u8 = 3;
pub const RAW_JZ: u8 = 4;
pub const RAW_JNZ: u8 = 5;
pub const RAW_NOP: u8 = 6;

/// Folded BF operation used before optimization and by the trace backend.
#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct RawOp {
    pub val: i32,
    pub w: u32,
    pub kind: u8,
    pub kind2: u8, // loop classification / heat flags
    pub aux: u16,
}

pub const LOOP_NORMAL: u8 = 0;
pub const LOOP_CLEAR: u8 = 1;
pub const LOOP_LINEAR: u8 = 2;
pub const LOOP_EVEN: u8 = 3;
pub const LOOP_IF_CLEAR: u8 = 4;
pub const LOOP_SCAN: u8 = 5;
pub const LOOP_BYTE: u8 = 6;
pub const LOOP_WALK: u8 = 7;
pub const LOOP_CACHE: u8 = 8;
pub const LOOP_UNCLASSIFIED: u8 = 255;
/// Aux flag: the loop entry condition was proven nonzero by dataflow.
pub const RAW_ALWAYS: u16 = 0x8000;

#[derive(Clone, Debug, Default)]
pub struct ParseInfo {
    pub n_cmd: u64,
    pub n_ops: usize,
    pub max_depth: u64,
    pub balanced: bool,
    pub err_pos: u64,
    pub err_cmd: u64,
    pub err_ch: u8,
    pub err_known: bool,
}

impl ParseInfo {
    pub fn bracket_error_message(&self) -> String {
        if self.err_ch == b']' {
            format!(
                "unmatched ']' at byte offset {} (command #{})",
                self.err_pos, self.err_cmd
            )
        } else if self.err_known {
            format!(
                "unmatched '[' at byte offset {} (this is the innermost one)",
                self.err_pos
            )
        } else {
            "unmatched '[' (position unknown)".to_string()
        }
    }
}

/// Optimized operation tags.
pub const OP_ADD: u8 = 0;
pub const OP_MOVE: u8 = 1;
pub const OP_OUT: u8 = 2;
pub const OP_IN: u8 = 3;
pub const OP_JZ: u8 = 4;
pub const OP_JNZ: u8 = 5;
pub const OP_CLEAR: u8 = 6;
pub const OP_LINEAR: u8 = 7;
pub const OP_SCAN: u8 = 8;
pub const OP_BYTE: u8 = 9;
pub const OP_WALK: u8 = 10;
pub const OP_IF_CLEAR: u8 = 11;
pub const OP_SET: u8 = 12;
pub const OP_NOP: u8 = 13;
pub const OP_CACHE_JZ: u8 = 14;
pub const OP_CACHE_JNZ: u8 = 15;

/// 16-byte optimized instruction.
/// `a`: offset / delta / target / special-table index
/// `b`: value / target / aux
/// `w`: original-command weight (for step accounting)
#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct Op {
    pub tag: u8,
    pub flags: u8,
    pub aux: u16,
    pub a: i32,
    pub b: i32,
    pub w: u32,
}

impl Op {
    #[inline]
    pub fn new(tag: u8, a: i32, b: i32, w: u32) -> Op {
        Op {
            tag,
            flags: 0,
            aux: 0,
            a,
            b,
            w,
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct LinearInfo {
    pub delta: u8,
    pub factor: u8,
    pub even: bool,
    pub divisor: u8,
    pub iter_weight: u64,
    pub low: i32,
    pub high: i32,
    /// (offset relative to loop cell, per-iteration delta)
    pub targets: Vec<(i32, i32)>,
    /// Original body ops, retained only when --max-steps needs an exact fallback.
    pub body: Vec<(u8, i32, u32)>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct ByteLoopInfo {
    pub kind: u8,
    pub pair_cost: u16,
    pub tail_cost: u16,
    pub flag: i8,
    pub join: i8,
    pub operand: i8,
    pub result: i8,
    pub low: i32,
    pub high: i32,
    pub body: Vec<(u8, i32, u32)>,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct WalkEffect {
    pub source: i32,
    pub dest: i32,
    pub amount: i32,
    pub transfer_steps: u64,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct CacheInfo {
    pub offsets: [i32; 8],
    pub count: u8,
    pub low: i32,
    pub high: i32,
    pub sig: Vec<(u8, i32)>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct WalkInfo {
    pub stride: i32,
    pub low: i32,
    pub high: i32,
    pub effects: [WalkEffect; 12],
    pub count: u8,
    pub base_steps: u64,
    pub max_steps: u64,
    pub body: Vec<(u8, i32, u32)>,
}

/// Modular inverse helper matching bf_run's iteration_factor().
#[inline]
pub fn iteration_factor(d: u8) -> u8 {
    let d = d as u32;
    let mut inv: u32 = 1;
    for _ in 0..3 {
        inv = inv.wrapping_mul(2u32.wrapping_sub(d.wrapping_mul(inv)));
    }
    (0u32.wrapping_sub(inv)) as u8
}
