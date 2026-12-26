//! LLVM-based AOT backend.
//!
//! The optimized IR is lowered to textual LLVM IR and compiled with an
//! external `clang` (LLVM) toolchain into position-independent x86-64 machine
//! code. The machine code is extracted from the object file (COFF on Windows,
//! ELF elsewhere) and cached in `.bfr_cache`; no linker or runtime library is
//! involved because generated code has no external relocations.
//!
//! The compiled unit is one native kernel per distinct cache-loop shape. A
//! shape is the loop body shared by many `CACHE_JZ`/`CACHE_JNZ` instances
//! (identical relative ops and weights). When the interpreter misses the
//! loop cache for a supported shape it calls the kernel with the current tape
//! pointer, and the kernel runs the remaining loop iterations natively; hits
//! and the cache probe stay in the interpreter. Programs whose cache loops
//! have no supported shape (or no clang toolchain) fall back to the x86 JIT
//! or the interpreter.
//!
//! Heatmaps never use this path: `--heatmap*` runs the tracing backend.

use crate::op::*;
use crate::optimizer::Program;
use std::fmt::Write as _;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};

pub const KIND_X86: u8 = 0;
pub const KIND_LLVM_KERNELS: u8 = 2;

pub fn encode_native(kind: u8, code: &[u8]) -> Vec<u8> {
    let mut v = Vec::with_capacity(code.len() + 1);
    v.push(kind);
    v.extend_from_slice(code);
    v
}

pub fn decode_native(blob: &[u8]) -> Option<(u8, &[u8])> {
    let (&kind, code) = blob.split_first()?;
    Some((kind, code))
}

/// Runtime loop-cache entry shared by the interpreter and native kernels.
/// `shape` is `u32::MAX` for an empty slot so zeroed/uninitialised memory can
/// never alias a real shape (shape ids stay below `u16::MAX >> 1`).
#[repr(C)]
#[derive(Clone, Copy)]
pub struct CacheEntry {
    pub shape: u32,
    pub pad: u32,
    pub input: u64,
    pub output: u64,
    pub steps: u64,
}

impl CacheEntry {
    pub const fn empty() -> CacheEntry {
        CacheEntry {
            shape: u32::MAX,
            pad: 0,
            input: 0,
            output: 0,
            steps: 0,
        }
    }
}

pub const CACHE_BITS: u32 = 16;
pub const CACHE_SIZE: usize = 1 << CACHE_BITS;

/// Context passed to compiled loop kernels. Field offsets are baked into the
/// generated IR through `offset_of!`, so layout changes stay in sync.
#[repr(C)]
pub struct KernelCtx {
    pub origin_ptr: *mut u8,
    pub steps: u64,
    pub dispatched: u64,
    pub min_addr: i64,
    pub max_addr: i64,
}

const OFF_STEPS: usize = std::mem::offset_of!(KernelCtx, steps);
const OFF_DISP: usize = std::mem::offset_of!(KernelCtx, dispatched);
const OFF_MIN: usize = std::mem::offset_of!(KernelCtx, min_addr);
const OFF_MAX: usize = std::mem::offset_of!(KernelCtx, max_addr);

/// Executable native kernel bundle loaded from a `.bfr_cache` blob.
///
/// Payload layout: `num_shapes: u32`, then one `u32` code offset per shape
/// (`u32::MAX` when unsupported), then the machine code. Offsets are relative
/// to the start of the code.
pub struct KernelRuntime {
    code: *mut u8,
    code_len: usize,
    offsets: Vec<Option<usize>>,
    pub supported: Vec<bool>,
    calls: AtomicU64,
}

impl KernelRuntime {
    pub fn new(payload: &[u8], prog: &Program) -> Option<KernelRuntime> {
        let n = u32le(payload, 0)? as usize;
        if n == 0 || n != prog.cache.len() {
            return None;
        }
        let code_start = 4usize.checked_add(n.checked_mul(4)?)?;
        if payload.len() <= code_start {
            return None;
        }
        let code = &payload[code_start..];
        let mut offsets = Vec::with_capacity(n);
        let mut supported = Vec::with_capacity(n);
        for i in 0..n {
            let off = u32le(payload, 4 + i * 4)?;
            if off == u32::MAX {
                offsets.push(None);
                supported.push(false);
            } else {
                let off = off as usize;
                if off >= code.len() {
                    return None;
                }
                offsets.push(Some(off));
                supported.push(true);
            }
        }
        if !supported.iter().any(|&b| b) {
            return None;
        }
        let p = crate::jit::exec_mem::alloc_exec(code)?;
        Some(KernelRuntime {
            code: p,
            code_len: code.len(),
            offsets,
            supported,
            calls: AtomicU64::new(0),
        })
    }

    pub fn code_bytes(&self) -> usize {
        self.code_len
    }

    pub fn call_count(&self) -> u64 {
        self.calls.load(Ordering::Relaxed)
    }

    /// Call the native kernel for `shape`: `void shapeN(ptr ctx, i64 base, i64 jz_w)`.
    #[inline]
    pub unsafe fn call(&self, ctx: &mut KernelCtx, shape: i32, base: i64, jz_w: u64) {
        let idx = shape as usize;
        let off = match self.offsets.get(idx) {
            Some(Some(o)) => *o,
            _ => return,
        };
        self.calls.fetch_add(1, Ordering::Relaxed);
        let f: extern "C" fn(*mut KernelCtx, i64, u64) =
            unsafe { std::mem::transmute(self.code.add(off)) };
        f(ctx as *mut KernelCtx, base, jz_w);
    }
}

impl Drop for KernelRuntime {
    fn drop(&mut self) {
        crate::jit::exec_mem::free_exec(self.code, self.code_len);
    }
}

// ---------------------------------------------------------------------------
// Shape analysis
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq)]
struct KOp {
    tag: u8,
    rel_a: i64,
    /// Branch target relative to the loop open for jump ops; otherwise the
    /// original `b` field (LINEAR table index, IF_CLEAR delta, add amount...).
    b: i32,
    w: u32,
    aux: u16,
}

#[derive(Clone)]
struct ShapeDef {
    id: u32,
    low: i64,
    high: i64,
    offsets: Vec<i64>,
    /// Body ops at relative indices 1..=len-1 (the last one is the closing
    /// `CACHE_JNZ`).
    body: Vec<KOp>,
    supported: bool,
}

/// Collect the unique `CACHE` loop shapes from `Program::ops` and check that
/// every instance of a shape has the same body (only the entry offset/exit
/// target/entry weight may differ). Shapes with unsupported ops or
/// inconsistent bodies stay `supported = false` and use the interpreter path.
fn analyze_shapes(prog: &Program) -> Vec<ShapeDef> {
    let n = prog.ops.len();
    let mut defs: Vec<Option<ShapeDef>> = vec![None; prog.cache.len()];
    let mut bad = vec![false; prog.cache.len()];
    for i in 0..n {
        let op = prog.ops[i];
        if op.tag != OP_CACHE_JZ {
            continue;
        }
        let aux = op.aux as usize;
        if aux >= prog.cache.len() {
            continue;
        }
        let exit = op.b as usize;
        if exit == 0 || exit > n {
            bad[aux] = true;
            continue;
        }
        let close = exit - 1;
        if close >= n
            || prog.ops[close].tag != OP_CACHE_JNZ
            || prog.ops[close].b as usize != i + 1
        {
            bad[aux] = true;
            continue;
        }
        let len = close - i + 1;
        let base_a = op.a as i64;
        if prog.ops[close].a as i64 != base_a {
            bad[aux] = true;
            continue;
        }
        let mut body = Vec::with_capacity(len - 1);
        let mut ok = true;
        for k in (i + 1)..=close {
            let o = prog.ops[k];
            let rel_a = o.a as i64 - base_a;
            let r = k - i;
            let is_close = r == len - 1;
            let is_jump = matches!(o.tag, OP_JZ | OP_JNZ | OP_CACHE_JZ | OP_CACHE_JNZ);
            let b = if is_jump {
                let t = o.b - i as i32;
                if t < 1 || t >= len as i32 {
                    ok = false;
                }
                t
            } else {
                o.b
            };
            if is_close {
                if o.tag != OP_CACHE_JNZ {
                    ok = false;
                }
            } else {
                match o.tag {
                    OP_ADD | OP_CLEAR | OP_IF_CLEAR | OP_SET | OP_NOP | OP_JZ | OP_JNZ
                    | OP_CACHE_JZ | OP_CACHE_JNZ => {}
                    OP_LINEAR => {
                        if o.b < 0
                            || o.b as usize >= prog.linear.len()
                            || prog.linear[o.b as usize].even
                        {
                            ok = false;
                        }
                    }
                    _ => ok = false,
                }
            }
            body.push(KOp {
                tag: o.tag,
                rel_a,
                b,
                w: o.w,
                aux: o.aux,
            });
        }
        if !ok {
            bad[aux] = true;
            continue;
        }
        let ci = &prog.cache[aux];
        let def = ShapeDef {
            id: aux as u32,
            low: ci.low as i64,
            high: ci.high as i64,
            offsets: ci.offsets[..ci.count as usize]
                .iter()
                .map(|&x| x as i64)
                .collect(),
            body,
            supported: true,
        };
        match &defs[aux] {
            Some(prev) => {
                if prev.body != def.body
                    || prev.low != def.low
                    || prev.high != def.high
                    || prev.offsets != def.offsets
                {
                    bad[aux] = true;
                }
            }
            None => defs[aux] = Some(def),
        }
    }
    defs.into_iter()
        .enumerate()
        .map(|(idx, d)| match d {
            Some(mut s) => {
                if bad[idx] {
                    s.supported = false;
                }
                s
            }
            None => ShapeDef {
                id: idx as u32,
                low: 0,
                high: 0,
                offsets: Vec::new(),
                body: Vec::new(),
                supported: false,
            },
        })
        .collect()
}

// ---------------------------------------------------------------------------
// LLVM IR emission for loop kernels
// ---------------------------------------------------------------------------

struct Ir {
    text: String,
    tmp: u64,
}

impl Ir {
    fn new(cap: usize) -> Ir {
        Ir {
            text: String::with_capacity(cap),
            tmp: 0,
        }
    }
    fn t(&mut self, p: &str) -> String {
        self.tmp += 1;
        format!("%{}{}", p, self.tmp)
    }
    fn line(&mut self, s: &str) {
        self.text.push_str("  ");
        self.text.push_str(s);
        self.text.push('\n');
    }
    fn label(&mut self, l: &str) {
        self.text.push_str(l);
        self.text.push_str(":\n");
    }
    fn fmt8(v: u8) -> i32 {
        v as i8 as i32
    }
    fn add_steps(&mut self, steps_p: &str, amount: &str) {
        let a = self.t("s");
        self.line(&format!("{} = load i64, ptr {}", a, steps_p));
        let b = self.t("s");
        self.line(&format!("{} = add i64 {}, {}", b, a, amount));
        self.line(&format!("store i64 {}, ptr {}", b, steps_p));
    }
    fn add_steps_imm(&mut self, steps_p: &str, amount: u64) {
        let a = self.t("s");
        self.line(&format!("{} = load i64, ptr {}", a, steps_p));
        let b = self.t("s");
        self.line(&format!("{} = add i64 {}, {}", b, a, amount as i64));
        self.line(&format!("store i64 {}, ptr {}", b, steps_p));
    }
    fn inc_disp(&mut self, disp_p: &str) {
        let a = self.t("d");
        self.line(&format!("{} = load i64, ptr {}", a, disp_p));
        let b = self.t("d");
        self.line(&format!("{} = add i64 {}, 1", b, a));
        self.line(&format!("store i64 {}, ptr {}", b, disp_p));
    }
    fn update_min(&mut self, min_p: &str, addr: &str) {
        let old = self.t("mn");
        self.line(&format!("{} = load i64, ptr {}", old, min_p));
        let c = self.t("c");
        self.line(&format!("{} = icmp slt i64 {}, {}", c, addr, old));
        let n = self.t("mn");
        self.line(&format!("{} = select i1 {}, i64 {}, i64 {}", n, c, addr, old));
        self.line(&format!("store i64 {}, ptr {}", n, min_p));
    }
    fn update_max(&mut self, max_p: &str, addr: &str) {
        let old = self.t("mx");
        self.line(&format!("{} = load i64, ptr {}", old, max_p));
        let c = self.t("c");
        self.line(&format!("{} = icmp sgt i64 {}, {}", c, addr, old));
        let n = self.t("mx");
        self.line(&format!("{} = select i1 {}, i64 {}, i64 {}", n, c, addr, old));
        self.line(&format!("store i64 {}, ptr {}", n, max_p));
    }
    fn update_range(&mut self, min_p: &str, max_p: &str, addr: &str) {
        self.update_min(min_p, addr);
        self.update_max(max_p, addr);
    }
    fn addr_of(&mut self, base: &str, rel: i64) -> String {
        if rel == 0 {
            return base.to_string();
        }
        let a = self.t("a");
        self.line(&format!("{} = add i64 {}, {}", a, base, rel));
        a
    }
    fn tape_ptr(&mut self, origin: &str, addr: &str) -> String {
        let p = self.t("p");
        self.line(&format!("{} = getelementptr i8, ptr {}, i64 {}", p, origin, addr));
        p
    }
    fn load_i8(&mut self, p: &str) -> String {
        let v = self.t("x");
        self.line(&format!("{} = load i8, ptr {}, align 1", v, p));
        v
    }
    fn store_i8(&mut self, p: &str, v: &str) {
        self.line(&format!("store i8 {}, ptr {}, align 1", v, p));
    }
}

fn emit_kernel_ir(shapes: &[ShapeDef], prog: &Program) -> String {
    let mut ir = Ir::new(1 << 16);
    let triple = if cfg!(windows) {
        "x86_64-pc-windows-msvc"
    } else if cfg!(target_os = "macos") {
        "x86_64-apple-darwin"
    } else {
        "x86_64-unknown-linux-gnu"
    };
    let _ = writeln!(ir.text, "target triple = \"{}\"", triple);
    let _ = writeln!(ir.text, "%CacheEntry = type {{ i32, i32, i64, i64, i64 }}");
    for s in shapes.iter().filter(|s| s.supported) {
        let _ = writeln!(
            ir.text,
            "define void @shape{}(ptr %ctx, i64 %base, i64 %jz_w) {{",
            s.id
        );
        ir.label("entry");
        let origin = ir.t("origin");
        ir.line(&format!("{} = load ptr, ptr %ctx", origin));
        // Promoted to registers by SROA; alloca avoids hand-written phi nodes.
        let steps_p = ir.t("steps.p");
        ir.line(&format!("{} = alloca i64", steps_p));
        let disp_p = ir.t("disp.p");
        ir.line(&format!("{} = alloca i64", disp_p));
        let min_p = ir.t("min.p");
        ir.line(&format!("{} = alloca i64", min_p));
        let max_p = ir.t("max.p");
        ir.line(&format!("{} = alloca i64", max_p));
        for (p, off) in [
            (&steps_p, OFF_STEPS),
            (&disp_p, OFF_DISP),
            (&min_p, OFF_MIN),
            (&max_p, OFF_MAX),
        ] {
            let g = ir.t("g");
            ir.line(&format!(
                "{} = getelementptr i8, ptr %ctx, i64 {}",
                g, off
            ));
            let v = ir.t("v");
            ir.line(&format!("{} = load i64, ptr {}", v, g));
            ir.line(&format!("store i64 {}, ptr {}", v, p));
        }
        emit_shape(
            &mut ir, s, prog, &origin, "%base", "%jz_w", "", &steps_p, &disp_p, &min_p, &max_p,
        );
        let _ = writeln!(ir.text, "}}");
    }
    ir.text
}

#[allow(clippy::too_many_arguments)]
fn emit_shape(
    ir: &mut Ir,
    s: &ShapeDef,
    prog: &Program,
    origin: &str,
    base: &str,
    jz_w: &str,
    cache: &str,
    steps_p: &str,
    disp_p: &str,
    min_p: &str,
    max_p: &str,
) {
    let _ = cache;
    let pfx = format!("sh{}", s.id);
    let lbl = |name: &str| format!("{}_{}", pfx, name);
    let l_ret = lbl("ret");
    // The interpreter already probed the loop cache and took the miss path;
    // the kernel executes the loop iterations until the loop cell reaches 0.
    ir.add_steps(steps_p, jz_w);
    let l_b1 = lbl("b1");
    ir.line(&format!("br label %{}", l_b1));

    let len = s.body.len() + 1; // relative indices 1..=len-1
    for (bi, ko) in s.body.iter().enumerate() {
        let r = bi + 1;
        let cur = lbl(&format!("b{}", r));
        ir.label(&cur);
        let is_close = r == len - 1;
        let next = if is_close {
            lbl("store")
        } else {
            lbl(&format!("b{}", r + 1))
        };
        let addr = ir.addr_of(base, ko.rel_a);
        match ko.tag {
            OP_NOP => {
                ir.add_steps_imm(steps_p, ko.w as u64);
                ir.inc_disp(disp_p);
                ir.line(&format!("br label %{}", next));
            }
            OP_ADD => {
                ir.update_range(min_p, max_p, &addr);
                let ptr = ir.tape_ptr(origin, &addr);
                let x = ir.load_i8(&ptr);
                let y = ir.t("y");
                ir.line(&format!(
                    "{} = add i8 {}, {}",
                    y,
                    x,
                    Ir::fmt8(ko.b as u8)
                ));
                ir.store_i8(&ptr, &y);
                ir.add_steps_imm(steps_p, ko.w as u64);
                ir.inc_disp(disp_p);
                ir.line(&format!("br label %{}", next));
            }
            OP_SET => {
                ir.update_range(min_p, max_p, &addr);
                let ptr = ir.tape_ptr(origin, &addr);
                ir.store_i8(&ptr, &Ir::fmt8(ko.b as u8).to_string());
                ir.add_steps_imm(steps_p, ko.w as u64);
                ir.inc_disp(disp_p);
                ir.line(&format!("br label %{}", next));
            }
            OP_CLEAR => {
                ir.update_range(min_p, max_p, &addr);
                let ptr = ir.tape_ptr(origin, &addr);
                let x = ir.load_i8(&ptr);
                let iter_w = if ko.aux != 0 { ko.aux as u64 } else { 2 };
                let nz = ir.t("nz");
                ir.line(&format!("{} = icmp ne i8 {}, 0", nz, x));
                let xz = ir.t("xz");
                ir.line(&format!("{} = zext i8 {} to i64", xz, x));
                let ex = ir.t("ex");
                ir.line(&format!("{} = mul i64 {}, {}", ex, xz, iter_w as i64));
                let sel = ir.t("ex");
                ir.line(&format!(
                    "{} = select i1 {}, i64 {}, i64 0",
                    sel, nz, ex
                ));
                let zero = Ir::fmt8(0);
                ir.store_i8(&ptr, &zero.to_string());
                ir.add_steps(steps_p, &sel);
                ir.add_steps_imm(steps_p, ko.w as u64);
                ir.inc_disp(disp_p);
                ir.line(&format!("br label %{}", next));
            }
            OP_IF_CLEAR => {
                let d = ko.b as i64;
                let addr2 = ir.addr_of(base, ko.rel_a + d);
                ir.update_range(min_p, max_p, &addr);
                ir.update_range(min_p, max_p, &addr2);
                let p1 = ir.tape_ptr(origin, &addr);
                let p2 = ir.tape_ptr(origin, &addr2);
                let x = ir.load_i8(&p1);
                let nz = ir.t("nz");
                ir.line(&format!("{} = icmp ne i8 {}, 0", nz, x));
                ir.add_steps_imm(steps_p, ko.w as u64);
                let l_nz = lbl(&format!("ifnz{}", r));
                let l_cont = lbl(&format!("ifc{}", r));
                ir.line(&format!(
                    "br i1 {}, label %{}, label %{}",
                    nz, l_nz, l_cont
                ));
                ir.label(&l_nz);
                let y = ir.load_i8(&p2);
                let xz = ir.t("xz");
                ir.line(&format!("{} = zext i8 {} to i64", xz, x));
                let yz = ir.t("yz");
                ir.line(&format!("{} = zext i8 {} to i64", yz, y));
                let s1 = ir.t("t");
                ir.line(&format!("{} = mul i64 {}, 2", s1, xz));
                let s2 = ir.t("t");
                ir.line(&format!("{} = mul i64 {}, 2", s2, yz));
                let s3 = ir.t("t");
                ir.line(&format!("{} = add i64 {}, {}", s3, s1, s2));
                let base_cost = 3 + 2 * d.abs();
                let s4 = ir.t("t");
                ir.line(&format!("{} = add i64 {}, {}", s4, s3, base_cost));
                ir.add_steps(steps_p, &s4);
                let zero = Ir::fmt8(0);
                ir.store_i8(&p1, &zero.to_string());
                ir.store_i8(&p2, &zero.to_string());
                ir.line(&format!("br label %{}", l_cont));
                ir.label(&l_cont);
                ir.inc_disp(disp_p);
                ir.line(&format!("br label %{}", next));
            }
            OP_LINEAR => {
                let info = &prog.linear[ko.b as usize];
                ir.update_range(min_p, max_p, &addr);
                let ptr = ir.tape_ptr(origin, &addr);
                let x = ir.load_i8(&ptr);
                let nz = ir.t("nz");
                ir.line(&format!("{} = icmp ne i8 {}, 0", nz, x));
                ir.add_steps_imm(steps_p, ko.w as u64);
                let l_go = lbl(&format!("lgo{}", r));
                let l_cont = lbl(&format!("lend{}", r));
                ir.line(&format!(
                    "br i1 {}, label %{}, label %{}",
                    nz, l_go, l_cont
                ));
                ir.label(&l_go);
                let n = ir.t("n");
                ir.line(&format!(
                    "{} = mul i8 {}, {}",
                    n,
                    x,
                    Ir::fmt8(info.factor)
                ));
                for &(toff, td) in &info.targets {
                    let ta = ir.addr_of(base, ko.rel_a + toff as i64);
                    let tp = ir.tape_ptr(origin, &ta);
                    let cell = ir.load_i8(&tp);
                    let delta = ir.t("td");
                    ir.line(&format!(
                        "{} = mul i8 {}, {}",
                        delta,
                        n,
                        Ir::fmt8(td as u8)
                    ));
                    let nc = ir.t("nc");
                    ir.line(&format!("{} = add i8 {}, {}", nc, cell, delta));
                    ir.store_i8(&tp, &nc);
                }
                let zero = Ir::fmt8(0);
                ir.store_i8(&ptr, &zero.to_string());
                let nz64 = ir.t("nz");
                ir.line(&format!("{} = zext i8 {} to i64", nz64, n));
                let iw = ir.t("iw");
                ir.line(&format!(
                    "{} = mul i64 {}, {}",
                    iw, nz64, info.iter_weight as i64
                ));
                ir.add_steps(steps_p, &iw);
                let lo_a = ir.addr_of(base, ko.rel_a + info.low as i64);
                let hi_a = ir.addr_of(base, ko.rel_a + info.high as i64);
                ir.update_min(min_p, &lo_a);
                ir.update_max(max_p, &hi_a);
                ir.line(&format!("br label %{}", l_cont));
                ir.label(&l_cont);
                ir.inc_disp(disp_p);
                ir.line(&format!("br label %{}", next));
            }
            OP_JZ | OP_JNZ | OP_CACHE_JZ | OP_CACHE_JNZ => {
                ir.update_range(min_p, max_p, &addr);
                let ptr = ir.tape_ptr(origin, &addr);
                let x = ir.load_i8(&ptr);
                ir.add_steps_imm(steps_p, ko.w as u64);
                ir.inc_disp(disp_p);
                let target = lbl(&format!("b{}", ko.b));
                if is_close {
                    // Closing loop check: repeat body or store cache entry.
                    let nz = ir.t("nz");
                    ir.line(&format!("{} = icmp ne i8 {}, 0", nz, x));
                    ir.line(&format!(
                        "br i1 {}, label %{}, label %{}",
                        nz, l_b1, next
                    ));
                } else {
                    let c = ir.t("c");
                    let jump_on_zero = matches!(ko.tag, OP_JZ | OP_CACHE_JZ);
                    if jump_on_zero {
                        ir.line(&format!("{} = icmp eq i8 {}, 0", c, x));
                    } else {
                        ir.line(&format!("{} = icmp ne i8 {}, 0", c, x));
                    }
                    ir.line(&format!(
                        "br i1 {}, label %{}, label %{}",
                        c, target, next
                    ));
                }
            }
            _ => {
                ir.line(&format!("br label %{}", next));
            }
        }
    }

    // Loop finished: branch to the shared write-back block.
    ir.label(&lbl("store"));
    ir.line(&format!("br label %{}", l_ret));

    // ---- write back state and return ----
    ir.label(&l_ret);
    for (p, off) in [
        (steps_p, OFF_STEPS),
        (disp_p, OFF_DISP),
        (min_p, OFF_MIN),
        (max_p, OFF_MAX),
    ] {
        let v = ir.t("rv");
        ir.line(&format!("{} = load i64, ptr {}", v, p));
        let g = ir.t("rg");
        ir.line(&format!("{} = getelementptr i8, ptr %ctx, i64 {}", g, off));
        ir.line(&format!("store i64 {}, ptr {}", v, g));
    }
    ir.line("ret void");
}

/// Compile all supported loop shapes into one native kernel function.
/// Returns the cache blob (kind prefix + machine code) or `None`.
pub fn compile_kernels(prog: &Program, clang: &Path, debug: bool) -> Option<Vec<u8>> {
    let t0 = std::time::Instant::now();
    let shapes = analyze_shapes(prog);
    let supported = shapes.iter().filter(|s| s.supported).count();
    if debug {
        eprintln!(
            "[bfr:debug] aot: analyzed {} cache loop shapes, {} supported",
            shapes.len(),
            supported
        );
    }
    if supported == 0 {
        if debug {
            eprintln!("[bfr:debug] aot: no supported loop shapes, LLVM backend skipped");
        }
        return None;
    }
    let ir = emit_kernel_ir(&shapes, prog);
    if debug {
        eprintln!(
            "[bfr:debug] aot: emitted LLVM IR ({} bytes) for {} kernels",
            ir.len(),
            supported
        );
    }
    let (code, syms) = compile_ir(clang, &ir, debug)?;
    let mut offsets = vec![u32::MAX; shapes.len()];
    for s in shapes.iter().filter(|s| s.supported) {
        let name = format!("shape{}", s.id);
        let off = syms
            .iter()
            .find(|(n, _)| *n == name)
            .map(|(_, o)| *o)?;
        if off as usize >= code.len() {
            if debug {
                eprintln!(
                    "[bfr:debug] aot: kernel symbol {} offset {} outside .text ({} bytes)",
                    name,
                    off,
                    code.len()
                );
            }
            return None;
        }
        offsets[s.id as usize] = off;
    }
    let mut blob = Vec::with_capacity(1 + 4 + offsets.len() * 4 + code.len());
    blob.push(KIND_LLVM_KERNELS);
    blob.extend_from_slice(&(shapes.len() as u32).to_le_bytes());
    for o in &offsets {
        blob.extend_from_slice(&o.to_le_bytes());
    }
    blob.extend_from_slice(&code);
    if debug {
        eprintln!(
            "[bfr:debug] aot: LLVM kernels ready: code={} bytes, offsets={} bytes, elapsed={:.3}s",
            code.len(),
            offsets.len() * 4,
            t0.elapsed().as_secs_f64()
        );
    }
    Some(blob)
}

// ---------------------------------------------------------------------------
// Toolchain discovery and object extraction
// ---------------------------------------------------------------------------

pub fn find_clang() -> Option<PathBuf> {
    for var in ["BFR_CLANG", "CLANG"] {
        if let Some(v) = std::env::var_os(var) {
            let p = PathBuf::from(&v);
            if p.is_file() {
                return Some(p);
            }
            if let Some(found) = search_path(&v.to_string_lossy()) {
                return Some(found);
            }
        }
    }
    let names: &[&str] = if cfg!(windows) {
        &["clang.exe", "clang"]
    } else {
        &["clang"]
    };
    if let Some(path) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path) {
            for n in names {
                let p = dir.join(n);
                if p.is_file() {
                    return Some(p);
                }
            }
        }
    }
    if cfg!(windows) {
        if let Some(local) = std::env::var_os("LOCALAPPDATA") {
            let ndk = PathBuf::from(local).join("Android").join("Sdk").join("ndk");
            if let Ok(rd) = fs::read_dir(&ndk) {
                let mut vers: Vec<PathBuf> = rd.filter_map(|e| e.ok().map(|e| e.path())).collect();
                vers.sort();
                for v in vers.iter().rev() {
                    let p = v
                        .join("toolchains")
                        .join("llvm")
                        .join("prebuilt")
                        .join("windows-x86_64")
                        .join("bin")
                        .join("clang.exe");
                    if p.is_file() {
                        return Some(p);
                    }
                }
            }
        }
        for p in [
            "C:/Program Files/LLVM/bin/clang.exe",
            "C:/Program Files (x86)/LLVM/bin/clang.exe",
            "C:/LLVM/bin/clang.exe",
        ] {
            let pb = PathBuf::from(p);
            if pb.is_file() {
                return Some(pb);
            }
        }
    } else {
        for p in [
            "/usr/bin/clang",
            "/usr/local/bin/clang",
            "/opt/homebrew/opt/llvm/bin/clang",
            "/usr/local/opt/llvm/bin/clang",
        ] {
            let pb = PathBuf::from(p);
            if pb.is_file() {
                return Some(pb);
            }
        }
    }
    None
}

fn search_path(name: &str) -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("PATH") {
        for dir in std::env::split_paths(&path) {
            let p = dir.join(name);
            if p.is_file() {
                return Some(p);
            }
            if cfg!(windows) && !name.ends_with(".exe") {
                let p = dir.join(format!("{}.exe", name));
                if p.is_file() {
                    return Some(p);
                }
            }
        }
    }
    None
}

static TMP_SEQ: AtomicU64 = AtomicU64::new(0);

/// Invoke clang on textual LLVM IR and extract the raw `.text` bytes of
/// `entry`. Fails (returns `None`) on compiler errors, relocations, or an
/// unexpected entry offset.
fn compile_ir(clang: &Path, ir: &str, debug: bool) -> Option<(Vec<u8>, Vec<(String, u32)>)> {
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let mut dirs = vec![std::env::temp_dir()];
    if let Ok(cwd) = std::env::current_dir() {
        if !dirs.contains(&cwd) {
            dirs.push(cwd);
        }
    }
    let name = format!("bfr_llvm_{}_{}", std::process::id(), seq);
    let mut ll = None;
    for dir in &dirs {
        let cand = dir.join(format!("{}.ll", name));
        if fs::write(&cand, ir).is_ok() {
            ll = Some(cand);
            break;
        }
    }
    let ll = match ll {
        Some(p) => p,
        None => {
            if debug {
                eprintln!("[bfr:debug] aot: failed to write temporary LLVM IR file");
            }
            return None;
        }
    };
    let obj = ll.with_extension("o");
    if debug {
        eprintln!(
            "[bfr:debug] aot: invoking clang: {} -O2 -c -x ir {}",
            clang.display(),
            ll.display()
        );
    }
    let mut cmd = Command::new(clang);
    if cfg!(windows) {
        cmd.arg("--target=x86_64-pc-windows-msvc")
            .arg("-mno-stack-arg-probe");
    } else if cfg!(target_os = "macos") {
        cmd.arg("--target=x86_64-apple-darwin");
    } else {
        cmd.arg("--target=x86_64-unknown-linux-gnu").arg("-fPIC");
    }
    cmd.arg("-O2")
        .arg("-fno-stack-protector")
        .arg("-fno-unwind-tables")
        .arg("-fno-asynchronous-unwind-tables")
        .arg("-c")
        .arg("-x")
        .arg("ir")
        .arg(&ll)
        .arg("-o")
        .arg(&obj);
    let out = cmd.output();
    let ok = out.as_ref().map(|o| o.status.success()).unwrap_or(false);
    if !ok && debug {
        match &out {
            Ok(o) => eprintln!(
                "[bfr:debug] aot: clang failed: {}",
                String::from_utf8_lossy(&o.stderr).trim()
            ),
            Err(e) => eprintln!("[bfr:debug] aot: failed to execute clang: {e}"),
        }
    }
    let _ = fs::remove_file(&ll);
    if !ok {
        let _ = fs::remove_file(&obj);
        return None;
    }
    let data = fs::read(&obj).ok();
    let _ = fs::remove_file(&obj);
    let data = match data {
        Some(d) => d,
        None => {
            if debug {
                eprintln!("[bfr:debug] aot: failed to read clang object file");
            }
            return None;
        }
    };
    let res = extract_text(&data);
    if res.is_none() && debug {
        eprintln!(
            "[bfr:debug] aot: failed to extract relocation-free .text from {} byte object",
            data.len()
        );
    }
    res
}

fn u16le(d: &[u8], o: usize) -> Option<u16> {
    Some(u16::from_le_bytes(d.get(o..o + 2)?.try_into().ok()?))
}
fn u32le(d: &[u8], o: usize) -> Option<u32> {
    Some(u32::from_le_bytes(d.get(o..o + 4)?.try_into().ok()?))
}
fn u64le(d: &[u8], o: usize) -> Option<u64> {
    Some(u64::from_le_bytes(d.get(o..o + 8)?.try_into().ok()?))
}

/// Extract `.text` and its symbols from a COFF (Windows) or ELF64 (Unix)
/// object; rejects objects with relocations.
fn extract_text(data: &[u8]) -> Option<(Vec<u8>, Vec<(String, u32)>)> {
    if data.len() >= 4 && data[0] == 0x7f && &data[1..4] == b"ELF" {
        extract_text_elf(data)
    } else {
        extract_text_coff(data)
    }
}

fn extract_text_coff(d: &[u8]) -> Option<(Vec<u8>, Vec<(String, u32)>)> {
    let machine = u16le(d, 0)?;
    if machine != 0x8664 {
        return None;
    }
    let nsec = u16le(d, 2)? as usize;
    let symptr = u32le(d, 8)? as usize;
    let nsyms = u32le(d, 12)? as usize;
    let optsize = u16le(d, 16)? as usize;
    let sec0 = 20 + optsize;
    let mut text_idx = None;
    let mut text_range = (0usize, 0usize);
    for i in 0..nsec {
        let o = sec0 + i * 40;
        let name = d.get(o..o + 8)?;
        let name = &name[..name.iter().position(|&b| b == 0).unwrap_or(8)];
        let rawsize = u32le(d, o + 16)? as usize;
        let rawptr = u32le(d, o + 20)? as usize;
        let nreloc = u16le(d, o + 32)?;
        if name == b".text" {
            if nreloc != 0 {
                return None;
            }
            text_idx = Some((i as u16) + 1);
            text_range = (rawptr, rawsize);
        }
    }
    let text_idx = text_idx?;
    let mut syms = Vec::new();
    let mut i = 0usize;
    while i < nsyms {
        let o = symptr + i * 18;
        let name_raw = d.get(o..o + 8)?;
        let value = u32le(d, o + 8)?;
        let secnum = u16le(d, o + 12)?;
        let naux = d.get(o + 17).copied()? as usize;
        let name_bytes: &[u8] = if name_raw[..4] == [0, 0, 0, 0] {
            let off = u32le(name_raw, 4)? as usize;
            let strtab = symptr + nsyms * 18;
            let s = d.get(strtab + off..)?;
            &s[..s.iter().position(|&b| b == 0).unwrap_or(s.len())]
        } else {
            &name_raw[..name_raw.iter().position(|&b| b == 0).unwrap_or(8)]
        };
        if secnum == text_idx {
            syms.push((String::from_utf8_lossy(name_bytes).into_owned(), value));
        }
        i += 1 + naux;
    }
    let (off, size) = text_range;
    Some((d.get(off..off + size)?.to_vec(), syms))
}

fn extract_text_elf(d: &[u8]) -> Option<(Vec<u8>, Vec<(String, u32)>)> {
    if d.len() < 64 || d[4] != 2 {
        return None; // ELF64 only
    }
    let shoff = u64le(d, 0x28)? as usize;
    let shentsize = u16le(d, 0x3a)? as usize;
    let shnum = u16le(d, 0x3c)? as usize;
    let shstrndx = u16le(d, 0x3e)? as usize;
    if shentsize < 64 || shnum == 0 || shstrndx >= shnum {
        return None;
    }
    let sh = |i: usize| -> Option<&[u8]> {
        d.get(shoff + i * shentsize..shoff + (i + 1) * shentsize)
    };
    let strsec = sh(shstrndx)?;
    let str_off = u64le(strsec, 0x18)? as usize;
    let str_size = u64le(strsec, 0x20)? as usize;
    let strtab = d.get(str_off..str_off + str_size)?;
    let mut text_idx = None;
    let mut text_range = (0usize, 0usize);
    for i in 0..shnum {
        let s = sh(i)?;
        let name_off = u32le(s, 0)? as usize;
        let sh_type = u32le(s, 4)?;
        let offset = u64le(s, 0x18)? as usize;
        let size = u64le(s, 0x20)? as usize;
        let name = strtab.get(name_off..)?;
        let name = &name[..name.iter().position(|&b| b == 0).unwrap_or(name.len())];
        if sh_type == 4 || sh_type == 9 {
            // SHT_RELA / SHT_REL: any relocation makes the code non-relocatable.
            return None;
        }
        if name == b".text" {
            text_idx = Some(i);
            text_range = (offset, size);
        }
    }
    let text_idx = text_idx?;
    let mut syms = Vec::new();
    for i in 0..shnum {
        let s = sh(i)?;
        let sh_type = u32le(s, 4)?;
        if sh_type != 2 {
            continue;
        }
        let sym_off = u64le(s, 0x18)? as usize;
        let sym_size = u64le(s, 0x20)? as usize;
        let entsize = u64le(s, 0x38)? as usize;
        if entsize < 24 || sym_size == 0 {
            continue;
        }
        let link = u32le(s, 0x28)? as usize;
        let lsec = sh(link)?;
        let loff = u64le(lsec, 0x18)? as usize;
        let lsize = u64le(lsec, 0x20)? as usize;
        let ltab = d.get(loff..loff + lsize)?;
        let mut k = 0usize;
        while k + entsize <= sym_size {
            let e = sym_off + k;
            let name_off = u32le(d, e)? as usize;
            let value = u64le(d, e + 8)?;
            let shndx = u16le(d, e + 6)?;
            let name = ltab.get(name_off..)?;
            let name = &name[..name.iter().position(|&b| b == 0).unwrap_or(name.len())];
            if shndx as usize == text_idx {
                syms.push((String::from_utf8_lossy(name).into_owned(), value as u32));
            }
            k += entsize;
        }
    }
    let (off, size) = text_range;
    Some((d.get(off..off + size)?.to_vec(), syms))
}
