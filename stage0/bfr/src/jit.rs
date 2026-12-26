//! x86-64 JIT / AOT backend.
//!
//! Compiles optimized IR to position-independent native code (relative jumps and
//! indirect calls through context function pointers only), so code bytes can be
//! stored in `.bfr_cache` for later AOT runs. Unsupported ops make the whole
//! program fall back to the optimizing interpreter. See `README.md`.

use crate::cli::{Backend, Config};
use crate::io::{InBuf, OutBuf};
use crate::op::*;
use crate::optimizer::Program;
use crate::stats::{RunStats, StopReason};
use crate::syscall::LinuxIo;
use crate::tape::Tape;
use std::time::Instant;

#[repr(C)]
pub struct JitCtx {
    pub origin_ptr: *mut u8,
    pub valid_lo: i64,
    pub valid_hi: i64,
    pub a: i64,
    pub steps: u64,
    pub dispatched: u64,
    pub min_addr: i64,
    pub max_addr: i64,
    pub stop: i32,
    pub guest_exited: i32,
    pub guest_status: i32,
    pub fail_addr: i64,
    pub tape: *mut Tape,
    pub out: *mut OutBuf,
    pub input: *mut InBuf,
    pub sys: *mut LinuxIo,
    pub fn_out: extern "C" fn(*mut JitCtx, u8) -> i32,
    pub fn_in: extern "C" fn(*mut JitCtx) -> i32,
    pub fn_ensure: extern "C" fn(*mut JitCtx, i64) -> i32,
    pub fn_ensure_range: extern "C" fn(*mut JitCtx, i64, i64) -> i32,
}

extern "C" fn jit_ensure_range(ctx: *mut JitCtx, lo: i64, hi: i64) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let tape = &mut *c.tape;
        if tape.grow_for_range(lo, hi).is_none() {
            c.stop = 1;
            c.fail_addr = if lo < 0 { lo } else { hi };
            return 1;
        }
        let base = tape.base_off as i64;
        c.origin_ptr = tape.mem.as_mut_ptr().offset(tape.base_off);
        c.valid_lo = -base;
        c.valid_hi = tape.cap as i64 - base;
        0
    }
}

extern "C" fn jit_ensure(ctx: *mut JitCtx, addr: i64) -> i32 {
    jit_ensure_range(ctx, addr, addr)
}

extern "C" fn jit_out(ctx: *mut JitCtx, b: u8) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let out = &mut *c.out;
        let input = &mut *c.input;
        let res = if c.sys.is_null() {
            out.push_byte(b)
        } else {
            (&mut *c.sys).out_byte(out, input, b)
        };
        if res.is_err() {
            c.stop = 2;
            return 1;
        }
        if !c.sys.is_null() {
            let s = &mut *c.sys;
            if s.exited {
                c.guest_exited = 1;
                c.guest_status = s.exit_status;
                return 2;
            }
        }
        0
    }
}

extern "C" fn jit_in(ctx: *mut JitCtx) -> i32 {
    unsafe {
        let c = &mut *ctx;
        let out = &mut *c.out;
        let input = &mut *c.input;
        let _ = out.flush_buf();
        let b = if !c.sys.is_null() {
            let s = &mut *c.sys;
            if let Some(r) = s.take_reply() {
                r
            } else {
                let ch = input.getc();
                if ch < 0 { 0 } else { ch as u8 }
            }
        } else {
            let ch = input.getc();
            if ch < 0 { 0 } else { ch as u8 }
        };
        b as i32
    }
}

const OFF_ORIGIN: i32 = std::mem::offset_of!(JitCtx, origin_ptr) as i32;
const OFF_LO: i32 = std::mem::offset_of!(JitCtx, valid_lo) as i32;
const OFF_HI: i32 = std::mem::offset_of!(JitCtx, valid_hi) as i32;
const OFF_A: i32 = std::mem::offset_of!(JitCtx, a) as i32;
const OFF_STEPS: i32 = std::mem::offset_of!(JitCtx, steps) as i32;
const OFF_DISP: i32 = std::mem::offset_of!(JitCtx, dispatched) as i32;
const OFF_MIN: i32 = std::mem::offset_of!(JitCtx, min_addr) as i32;
const OFF_MAX: i32 = std::mem::offset_of!(JitCtx, max_addr) as i32;
const OFF_STOP: i32 = std::mem::offset_of!(JitCtx, stop) as i32;
const OFF_FOUT: i32 = std::mem::offset_of!(JitCtx, fn_out) as i32;
const OFF_FIN: i32 = std::mem::offset_of!(JitCtx, fn_in) as i32;
const OFF_FENS: i32 = std::mem::offset_of!(JitCtx, fn_ensure) as i32;
const OFF_FENSR: i32 = std::mem::offset_of!(JitCtx, fn_ensure_range) as i32;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Cc {
    Jl,
    Jge,
    Je,
    Jne,
    Jle,
}

struct Emitter {
    code: Vec<u8>,
    labels: Vec<Option<usize>>,
    fixups: Vec<(usize, usize)>,
    bail: usize,
}

impl Emitter {
    fn new(nops: usize) -> Emitter {
        let mut labels = vec![None; nops + 1];
        // Further local labels are appended by new_label.
        labels.push(None); // bail
        let bail = labels.len() - 1;
        Emitter {
            code: Vec::with_capacity(nops * 32 + 256),
            labels,
            fixups: Vec::new(),
            bail,
        }
    }
    fn new_label(&mut self) -> usize {
        self.labels.push(None);
        self.labels.len() - 1
    }
    fn bind(&mut self, l: usize) {
        self.labels[l] = Some(self.code.len());
    }
    fn emit(&mut self, b: &[u8]) {
        self.code.extend_from_slice(b);
    }
    fn i32(&mut self, v: i32) {
        self.code.extend_from_slice(&v.to_le_bytes());
    }
    fn u32(&mut self, v: u32) {
        self.code.extend_from_slice(&v.to_le_bytes());
    }
    fn u64(&mut self, v: u64) {
        self.code.extend_from_slice(&v.to_le_bytes());
    }
    fn jcc(&mut self, cc: Cc, l: usize) {
        self.emit(&[0x0f]);
        match cc {
            Cc::Jl => self.emit(&[0x8c]),
            Cc::Jge => self.emit(&[0x8d]),
            Cc::Je => self.emit(&[0x84]),
            Cc::Jne => self.emit(&[0x85]),
            Cc::Jle => self.emit(&[0x8e]),
        }
        let pos = self.code.len();
        self.i32(0);
        self.fixups.push((pos, l));
    }
    fn jmp(&mut self, l: usize) {
        self.emit(&[0xe9]);
        let pos = self.code.len();
        self.i32(0);
        self.fixups.push((pos, l));
    }
    fn finish(mut self) -> Option<Vec<u8>> {
        for (pos, l) in self.fixups {
            let target = self.labels[l]?;
            let rel = target as i64 - (pos as i64 + 4);
            if rel < i32::MIN as i64 || rel > i32::MAX as i64 {
                return None;
            }
            self.code[pos..pos + 4].copy_from_slice(&(rel as i32).to_le_bytes());
        }
        Some(self.code)
    }

    // ---- instruction encoding ----
    fn lea_rax_r13(&mut self, disp: i64) {
        if disp < i32::MIN as i64 || disp > i32::MAX as i64 {
            // Out-of-range offsets are rejected by the pre-compile checks.
            return;
        }
        self.emit(&[0x49, 0x8d, 0x85]);
        self.i32(disp as i32);
    }
    fn lea_rcx_r13(&mut self, disp: i64) {
        self.emit(&[0x49, 0x8d, 0x8d]);
        self.i32(disp as i32);
    }
    fn mov_arg0_ctx(&mut self) {
        if cfg!(windows) {
            self.emit(&[0x48, 0x89, 0xe9]); // mov rcx, rbp
        } else {
            self.emit(&[0x48, 0x89, 0xef]); // mov rdi, rbp
        }
    }
    fn mov_arg1_rax(&mut self) {
        if cfg!(windows) {
            self.emit(&[0x48, 0x89, 0xc2]); // mov rdx, rax
        } else {
            self.emit(&[0x48, 0x89, 0xc6]); // mov rsi, rax
        }
    }
    fn mov_arg1_rdx_from_rcx(&mut self) {
        // Unix: arg1=lo is rsi (from rax), arg2=hi is rdx (from rcx)
        if cfg!(windows) {
            self.emit(&[0x48, 0x89, 0xca]); // mov rdx, rcx (lo already rdx? not used)
        } else {
            self.emit(&[0x48, 0x89, 0xca]); // mov rdx, rcx
        }
    }
    fn mov_arg2_rcx(&mut self) {
        if cfg!(windows) {
            self.emit(&[0x49, 0x89, 0xc8]); // mov r8, rcx
        } else {
            self.emit(&[0x48, 0x89, 0xca]); // mov rdx, rcx
        }
    }
    fn movzx_out_arg(&mut self) {
        if cfg!(windows) {
            self.movzx_edx_r12_rax();
        } else {
            self.movzx_esi_r12_rax();
        }
    }
    fn call_ctx(&mut self, off: i32) {
        self.emit(&[0xff, 0x95]);
        self.i32(off);
    }
    fn cmp_rax_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x3b, 0x85]);
        self.i32(off);
    }
    fn cmp_rcx_ctx(&mut self, off: i32) {
        self.emit(&[0x48, 0x3b, 0x8d]);
        self.i32(off);
    }
    fn mov_r12_ctx(&mut self, off: i32) {
        self.emit(&[0x4c, 0x8b, 0xa5]);
        self.i32(off);
    }
    fn mov_ctx_r13(&mut self, off: i32) {
        self.emit(&[0x4c, 0x89, 0xad]);
        self.i32(off);
    }
    fn mov_ctx_r14(&mut self, off: i32) {
        self.emit(&[0x4c, 0x89, 0xb5]);
        self.i32(off);
    }
    fn mov_ctx_r15(&mut self, off: i32) {
        self.emit(&[0x4c, 0x89, 0xbd]);
        self.i32(off);
    }
    fn mov_ctx_rbx(&mut self, off: i32) {
        self.emit(&[0x48, 0x89, 0x9d]);
        self.i32(off);
    }
    fn mov_ctx_rsi(&mut self, off: i32) {
        self.emit(&[0x48, 0x89, 0xb5]);
        self.i32(off);
    }
    fn mov_eax_ctx(&mut self, off: i32) {
        self.emit(&[0x8b, 0x85]);
        self.i32(off);
    }
    fn mov_rdx_rax(&mut self) {
        self.emit(&[0x48, 0x89, 0xc2]);
    }
    fn add_r13_imm(&mut self, v: i32) {
        self.emit(&[0x49, 0x81, 0xc5]);
        self.i32(v);
    }
    fn add_r14_imm(&mut self, v: u64) {
        if v == 0 {
            return;
        }
        if v <= i32::MAX as u64 {
            self.emit(&[0x49, 0x81, 0xc6]);
            self.i32(v as i32);
        } else {
            self.emit(&[0x48, 0xb8]);
            self.u64(v);
            self.emit(&[0x49, 0x01, 0xc6]);
        }
    }
    fn imul_edx_eax_imm(&mut self, v: i32) {
        self.emit(&[0x69, 0xd0]);
        self.i32(v);
    }
    fn imul_ecx_edx_imm(&mut self, v: i32) {
        self.emit(&[0x69, 0xca]);
        self.i32(v);
    }
    fn imul_rdx_rax_imm(&mut self, v: i32) {
        self.emit(&[0x48, 0x69, 0xd0]);
        self.i32(v);
    }
    fn imul_rdx_rdx_const(&mut self, v: u64) {
        if v <= i32::MAX as u64 {
            self.emit(&[0x48, 0x69, 0xd2]);
            self.i32(v as i32);
        } else {
            self.emit(&[0x48, 0xb9]);
            self.u64(v);
            self.emit(&[0x48, 0x0f, 0xaf, 0xd1]);
        }
    }
    fn and_edx_0xff(&mut self) {
        self.emit(&[0x81, 0xe2, 0xff, 0x00, 0x00, 0x00]);
    }
    fn movzx_eax_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x04, 0x04]);
    }
    fn movzx_edx_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x14, 0x04]);
    }
    fn movzx_esi_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x34, 0x04]);
    }
    fn movzx_ecx_r12_rax(&mut self) {
        self.emit(&[0x49, 0x0f, 0xb6, 0x0c, 0x04]);
    }
    fn store_dl_r12_rax(&mut self) {
        self.emit(&[0x49, 0x88, 0x14, 0x04]);
    }
    fn store_al_r12_rcx(&mut self) {
        self.emit(&[0x49, 0x88, 0x04, 0x0c]);
    }
    fn store_zero_r12_rax(&mut self) {
        self.emit(&[0x49, 0xc6, 0x04, 0x04, 0x00]);
    }
    fn add_imm8_r12_rax(&mut self, v: u8) {
        self.emit(&[0x49, 0x80, 0x04, 0x04, v]);
    }
    fn add_cl_r12_rax(&mut self) {
        self.emit(&[0x49, 0x00, 0x0c, 0x04]);
    }
    fn test_eax(&mut self) {
        self.emit(&[0x85, 0xc0]);
    }
    fn update_min_rax(&mut self) {
        self.emit(&[0x48, 0x39, 0xd8]);
        let skip = self.new_label();
        self.jcc(Cc::Jge, skip);
        self.emit(&[0x48, 0x89, 0xc3]);
        self.bind(skip);
    }
    fn update_max_rax(&mut self) {
        self.emit(&[0x48, 0x39, 0xf0]);
        let skip = self.new_label();
        self.jcc(Cc::Jle, skip);
        self.emit(&[0x48, 0x89, 0xc6]);
        self.bind(skip);
    }
    fn update_min_r13(&mut self) {
        self.emit(&[0x49, 0x39, 0xdd]);
        let skip = self.new_label();
        self.jcc(Cc::Jge, skip);
        self.emit(&[0x4c, 0x89, 0xeb]);
        self.bind(skip);
    }
    fn update_max_r13(&mut self) {
        self.emit(&[0x49, 0x39, 0xf5]);
        let skip = self.new_label();
        self.jcc(Cc::Jle, skip);
        self.emit(&[0x4c, 0x89, 0xee]);
        self.bind(skip);
    }

    /// Ensure r13 + off is within the valid tape range and leave rax = that address.
    fn ensure_addr(&mut self, off: i64) {
        self.lea_rax_r13(off);
        let slow = self.new_label();
        let ok = self.new_label();
        self.cmp_rax_ctx(OFF_LO);
        self.jcc(Cc::Jl, slow);
        self.cmp_rax_ctx(OFF_HI);
        self.jcc(Cc::Jl, ok);
        self.bind(slow);
        self.mov_arg1_rax();
        self.mov_arg0_ctx();
        self.call_ctx(OFF_FENS);
        self.test_eax();
        self.jcc(Cc::Jne, self.bail);
        self.mov_r12_ctx(OFF_ORIGIN);
        self.lea_rax_r13(off);
        self.bind(ok);
    }

    /// Ensure [r13+lo, r13+hi] is within the valid tape range; rax is not preserved.
    fn ensure_range(&mut self, lo: i64, hi: i64) {
        self.lea_rax_r13(lo);
        self.lea_rcx_r13(hi);
        let slow = self.new_label();
        let ok = self.new_label();
        self.cmp_rax_ctx(OFF_LO);
        self.jcc(Cc::Jl, slow);
        self.cmp_rcx_ctx(OFF_HI);
        self.jcc(Cc::Jl, ok);
        self.bind(slow);
        if cfg!(windows) {
            self.mov_arg1_rax(); // rdx = lo
            self.mov_arg2_rcx(); // r8 = hi
        } else {
            self.mov_arg1_rax(); // rsi = lo
            self.mov_arg2_rcx(); // rdx = hi
        }
        self.mov_arg0_ctx();
        self.call_ctx(OFF_FENSR);
        self.test_eax();
        self.jcc(Cc::Jne, self.bail);
        self.mov_r12_ctx(OFF_ORIGIN);
        self.bind(ok);
    }
}

pub fn compile_program(prog: &Program, cfg: &Config) -> Option<Vec<u8>> {
    if cfg.max_steps != 0 {
        return None;
    }
    let nops = prog.ops.len();
    for op in &prog.ops {
        match op.tag {
            OP_ADD | OP_MOVE | OP_OUT | OP_IN | OP_CLEAR | OP_SET | OP_NOP | OP_JZ | OP_JNZ
            | OP_CACHE_JZ | OP_CACHE_JNZ | OP_IF_CLEAR => {}
            OP_LINEAR => {
                let info = prog.linear.get(op.b as usize)?;
                if info.even {
                    return None;
                }
            }
            _ => return None,
        }
    }
    // Cap native code size so long unrolled programs do not create oversized images.
    let mut est_bytes: u64 = 0;
    for op in &prog.ops {
        est_bytes += match op.tag {
            OP_ADD | OP_MOVE | OP_SET | OP_OUT | OP_IN => 96,
            OP_NOP => 8,
            OP_CLEAR => 144,
            OP_LINEAR => 264,
            OP_IF_CLEAR => 224,
            OP_JZ | OP_JNZ | OP_CACHE_JZ | OP_CACHE_JNZ => 96,
            _ => return None,
        };
        if est_bytes > 16 * 1024 * 1024 {
            return None;
        }
    }
    // Check that every offset fits in disp32.
    for op in &prog.ops {
        let base = op.a as i64;
        match op.tag {
            OP_LINEAR => {
                let info = prog.linear.get(op.b as usize)?;
                let lo = base + info.low as i64;
                let hi = base + info.high as i64;
                if lo < i32::MIN as i64 || hi > i32::MAX as i64 {
                    return None;
                }
                for &(toff, _) in &info.targets {
                    let d = base + toff as i64;
                    if d < i32::MIN as i64 || d > i32::MAX as i64 {
                        return None;
                    }
                }
            }
            OP_JZ | OP_JNZ | OP_CACHE_JZ | OP_CACHE_JNZ => {
                if op.b < 0 || op.b as usize > nops {
                    return None;
                }
            }
            OP_IF_CLEAR => {
                let d = op.b as i64;
                let lo = base.min(base + d);
                let hi = base.max(base + d);
                if lo < i32::MIN as i64 || hi > i32::MAX as i64 {
                    return None;
                }
                if 3 + 2 * d.abs() > i32::MAX as i64 {
                    return None;
                }
            }
            _ => {}
        }
    }
    let mut e = Emitter::new(nops);
    // prologue
    e.emit(&[0x55, 0x53, 0x56, 0x57, 0x41, 0x54, 0x41, 0x55, 0x41, 0x56, 0x41, 0x57]);
    e.emit(&[0x48, 0x83, 0xec, 0x28]);
    e.emit(&[0x48, 0x89, 0xcd]); // mov rbp, rcx
    e.mov_r12_ctx(OFF_ORIGIN);
    e.emit(&[0x4c, 0x8b, 0xad]); // mov r13, [rbp+OFF_A]
    e.i32(OFF_A);
    e.emit(&[0x4c, 0x8b, 0xb5]); // mov r14, [rbp+OFF_STEPS]
    e.i32(OFF_STEPS);
    e.emit(&[0x4c, 0x8b, 0xbd]); // mov r15, [rbp+OFF_DISP]
    e.i32(OFF_DISP);
    e.emit(&[0x48, 0x8b, 0x9d]); // mov rbx, [rbp+OFF_MIN]
    e.i32(OFF_MIN);
    e.emit(&[0x48, 0x8b, 0xb5]); // mov rsi, [rbp+OFF_MAX]
    e.i32(OFF_MAX);

    for pc in 0..nops {
        e.bind(pc);
        let op = prog.ops[pc];
        match op.tag {
            OP_NOP => {
                e.add_r14_imm(op.w as u64);
            }
            OP_ADD => {
                e.ensure_addr(op.a as i64);
                e.add_imm8_r12_rax(op.b as u8);
                e.add_r14_imm(op.w as u64);
                e.update_min_rax();
                e.update_max_rax();
                e.emit(&[0x49, 0xff, 0xc7]); // inc r15
            }
            OP_MOVE => {
                e.add_r13_imm(op.a);
                e.add_r14_imm(op.w as u64);
                e.update_min_r13();
                e.update_max_r13();
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_SET => {
                e.ensure_addr(op.a as i64);
                e.emit(&[0x49, 0xc6, 0x04, 0x04, 0x00]);
                e.emit(&[0x49, 0x80, 0x04, 0x04, op.b as u8]);
                e.add_r14_imm(op.w as u64);
                e.update_min_rax();
                e.update_max_rax();
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_CLEAR => {
                let iter_w = if op.aux != 0 { op.aux as u64 } else { 2 };
                e.ensure_addr(op.a as i64);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.imul_rdx_rax_imm(iter_w.min(i32::MAX as u64) as i32);
                e.emit(&[0x49, 0x01, 0xd6]); // add r14, rdx
                e.lea_rax_r13(op.a as i64);
                e.store_zero_r12_rax();
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_LINEAR => {
                let info = &prog.linear[op.b as usize];
                let off = op.a as i64;
                e.ensure_addr(off);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.ensure_range(off + info.low as i64, off + info.high as i64);
                e.lea_rax_r13(off);
                e.movzx_eax_r12_rax();
                e.imul_edx_eax_imm(info.factor as i32);
                e.and_edx_0xff();
                // Keep n*iter_weight in r8 so rdx=n stays available for the target cells.
                e.emit(&[0x49, 0x89, 0xd0]); // mov r8, rdx
                if info.iter_weight <= i32::MAX as u64 {
                    e.emit(&[0x4d, 0x69, 0xc0]);
                    e.i32(info.iter_weight as i32);
                } else {
                    e.emit(&[0x49, 0xb9]);
                    e.u64(info.iter_weight);
                    e.emit(&[0x4d, 0x0f, 0xaf, 0xc1]);
                }
                e.emit(&[0x4d, 0x01, 0xc6]); // add r14, r8
                for &(toff, td) in &info.targets {
                    e.lea_rax_r13(off + toff as i64);
                    e.imul_ecx_edx_imm(td);
                    e.add_cl_r12_rax();
                }
                e.lea_rax_r13(off);
                e.store_zero_r12_rax();
                e.lea_rax_r13(off + info.low as i64);
                e.update_min_rax();
                e.lea_rax_r13(off + info.high as i64);
                e.update_max_rax();
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_OUT => {
                e.ensure_addr(op.a as i64);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_out_arg();
                e.mov_arg0_ctx();
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
                e.call_ctx(OFF_FOUT);
                e.test_eax();
                e.jcc(Cc::Jne, e.bail);
            }
            OP_IN => {
                e.ensure_addr(op.a as i64);
                e.update_min_rax();
                e.update_max_rax();
                e.mov_arg0_ctx();
                e.call_ctx(OFF_FIN);
                e.lea_rcx_r13(op.a as i64);
                e.store_al_r12_rcx();
                e.add_r14_imm(op.w as u64);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_IF_CLEAR => {
                let off = op.a as i64;
                let d = op.b as i64;
                let lo = off.min(off + d);
                let hi = off.max(off + d);
                e.ensure_range(lo, hi);
                e.lea_rax_r13(lo);
                e.update_min_rax();
                e.lea_rax_r13(hi);
                e.update_max_rax();
                e.lea_rax_r13(off);
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                let done = e.new_label();
                e.test_eax();
                e.jcc(Cc::Je, done);
                e.emit(&[0x89, 0xc2]); // mov edx, eax
                e.emit(&[0x01, 0xd2]); // add edx, edx
                e.lea_rax_r13(off + d);
                e.movzx_eax_r12_rax();
                e.emit(&[0x01, 0xc0]); // add eax, eax
                e.emit(&[0x01, 0xc2]); // add edx, eax
                let base_cost = (3 + 2 * d.abs()) as i32;
                e.emit(&[0x81, 0xc2]);
                e.i32(base_cost);
                e.emit(&[0x49, 0x01, 0xd6]); // add r14, rdx
                e.lea_rax_r13(off);
                e.store_zero_r12_rax();
                e.lea_rax_r13(off + d);
                e.store_zero_r12_rax();
                e.bind(done);
                e.emit(&[0x49, 0xff, 0xc7]); // inc r15
            }
            OP_JZ | OP_CACHE_JZ => {
                e.ensure_addr(op.a as i64);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                e.test_eax();
                e.jcc(Cc::Je, op.b as usize);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            OP_JNZ | OP_CACHE_JNZ => {
                e.ensure_addr(op.a as i64);
                e.update_min_rax();
                e.update_max_rax();
                e.movzx_eax_r12_rax();
                e.add_r14_imm(op.w as u64);
                e.test_eax();
                e.jcc(Cc::Jne, op.b as usize);
                e.emit(&[0x49, 0xff, 0xc7]);
            }
            _ => return None,
        }
    }
    e.bind(nops);
    e.bind(e.bail);
    // epilogue
    e.mov_ctx_r13(OFF_A);
    e.mov_ctx_r14(OFF_STEPS);
    e.mov_ctx_r15(OFF_DISP);
    e.mov_ctx_rbx(OFF_MIN);
    e.mov_ctx_rsi(OFF_MAX);
    e.mov_eax_ctx(OFF_STOP);
    e.emit(&[0x48, 0x83, 0xc4, 0x28]);
    e.emit(&[0x41, 0x5f, 0x41, 0x5e, 0x41, 0x5d, 0x41, 0x5c, 0x5f, 0x5e, 0x5b, 0x5d, 0xc3]);
    let code = e.finish()?;
    Some(code)
}

#[cfg(windows)]
pub(crate) mod exec_mem {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn VirtualAlloc(addr: *mut c_void, size: usize, alloc_type: u32, protect: u32) -> *mut c_void;
        fn VirtualFree(addr: *mut c_void, size: usize, free_type: u32) -> i32;
        fn FlushInstructionCache(process: *mut c_void, base: *const c_void, size: usize) -> i32;
        fn GetCurrentProcess() -> *mut c_void;
    }
    pub fn alloc_exec(code: &[u8]) -> Option<*mut u8> {
        unsafe {
            let p = VirtualAlloc(std::ptr::null_mut(), code.len(), 0x3000, 0x40);
            if p.is_null() {
                return None;
            }
            std::ptr::copy_nonoverlapping(code.as_ptr(), p as *mut u8, code.len());
            FlushInstructionCache(GetCurrentProcess(), p, code.len());
            Some(p as *mut u8)
        }
    }
    pub fn free_exec(p: *mut u8, size: usize) {
        unsafe {
            VirtualFree(p as *mut c_void, size, 0x8000);
        }
    }
}

#[cfg(not(windows))]
pub(crate) mod exec_mem {
    pub fn alloc_exec(code: &[u8]) -> Option<*mut u8> {
        unsafe {
            let p = libc::mmap(
                std::ptr::null_mut(),
                code.len(),
                libc::PROT_READ | libc::PROT_WRITE | libc::PROT_EXEC,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            if p == libc::MAP_FAILED {
                return None;
            }
            std::ptr::copy_nonoverlapping(code.as_ptr(), p as *mut u8, code.len());
            libc::__clear_cache(p as *mut i8, (p as *mut u8).add(code.len()) as *mut i8);
            Some(p as *mut u8)
        }
    }
    pub fn free_exec(p: *mut u8, size: usize) {
        unsafe {
            libc::munmap(p as *mut libc::c_void, size);
        }
    }
}

pub fn run_native(
    code: &[u8],
    prog: &Program,
    cfg: &Config,
    tape: &mut Tape,
    out: &mut OutBuf,
    input: &mut InBuf,
    sys: &mut Option<LinuxIo>,
) -> Option<RunStats> {
    let p = exec_mem::alloc_exec(code)?;
    let t0 = Instant::now();
    let base = tape.base_off as i64;
    let mut ctx = JitCtx {
        origin_ptr: unsafe { tape.mem.as_mut_ptr().offset(tape.base_off) },
        valid_lo: -base,
        valid_hi: tape.cap as i64 - base,
        a: 0,
        steps: 0,
        dispatched: 0,
        min_addr: 0,
        max_addr: 0,
        stop: 0,
        guest_exited: 0,
        guest_status: 0,
        fail_addr: 0,
        tape: tape as *mut Tape,
        out: out as *mut OutBuf,
        input: input as *mut InBuf,
        sys: match sys.as_mut() {
            Some(s) => s as *mut LinuxIo,
            None => std::ptr::null_mut(),
        },
        fn_out: jit_out,
        fn_in: jit_in,
        fn_ensure: jit_ensure,
        fn_ensure_range: jit_ensure_range,
    };
    let f: extern "C" fn(*mut JitCtx) -> i32 = unsafe { std::mem::transmute(p) };
    let _ret = f(&mut ctx);
    let elapsed = t0.elapsed().as_secs_f64();
    exec_mem::free_exec(p, code.len());

    let mut stats = RunStats {
        program_ops: prog.folded_ops,
        optimized_ops: prog.ops.len(),
        program_cmds: prog.info.n_cmd,
        max_depth: prog.info.max_depth,
        backend: match cfg.backend {
            Backend::Aot => "aot",
            _ => "jit",
        },
        jit_chunks: 1,
        jit_code_bytes: code.len(),
        jit_entries: 1,
        ..RunStats::default()
    };
    stats.steps = ctx.steps;
    stats.dispatched = ctx.dispatched;
    stats.min_addr = ctx.min_addr;
    stats.max_addr = ctx.max_addr;
    stats.tape_cap = tape.cap;
    stats.run_seconds = elapsed;
    if ctx.guest_exited != 0 {
        stats.guest_exited = true;
        stats.guest_status = ctx.guest_status;
    }
    stats.stop = match ctx.stop {
        0 => StopReason::Normal,
        1 => {
            let addr = ctx.fail_addr;
            if addr < 0 {
                eprintln!("[bfr] error: data pointer moved below address 0 (address {addr})");
            } else {
                eprintln!(
                    "[bfr] error: data pointer out of tape bounds (address {addr}, --max-tape {})",
                    cfg.max_tape
                );
            }
            StopReason::Tape
        }
        2 => StopReason::Io,
        _ => StopReason::Other,
    };
    tape.min_addr = ctx.min_addr;
    tape.max_addr = ctx.max_addr;
    Some(stats)
}
