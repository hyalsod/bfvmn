//! Local byte data flow for guarded cell runs.
//!
//! The enclosing run checks its entire footprint and accounts for the fixed
//! costs. Within it each byte definition gets a value number. Transfers into
//! zero cells can share a value, including the temporary in a restoring copy.
//! Only the final definition of a cell reaches memory. A value also carries
//! the sum of its dynamic step coefficients, even if all its stores die.
//!
//! The emitter uses six scratch registers saved or available in the native frame and
//! EAX for arithmetic. Every computed value is zero-extended after wrapping.
//! There are no calls, branches, or side exits here. If a definition would
//! need a spill, discard the trial bytes and use the ordinary cell emitter.

use super::*;

type Id = usize;

#[derive(Clone, Copy)]
enum Expr {
    Load(i32),
    Const(u8),
    Add(Id, Id),
    AddImm(Id, u8),
    Sub(Id, Id),
    Mul(Id, u8),
    Half(Id),
    Bit(Id),
    Min(Id, Id),
    Greater(Id, Id),
    Select(Id, Id, Id),
    Nonzero(Id),
    KeepIfZero(Id, Id),
}

use Expr::*;

struct Value {
    expr: Expr,
    weight: i64,
    last: usize,
    reg: u8,
}

struct Cell {
    addr: i32,
    initial: Id,
    value: Id,
}

#[derive(Default)]
struct Plan {
    values: Vec<Value>,
    cells: Vec<Cell>,
    fixed: u64,
}

impl Plan {
    fn push(&mut self, expr: Expr) -> Id {
        let id = self.values.len();
        self.values.push(Value {
            expr,
            weight: 0,
            last: 0,
            reg: 0,
        });
        id
    }

    fn constant(&self, id: Id) -> Option<u8> {
        if let Const(x) = self.values[id].expr {
            Some(x)
        } else {
            None
        }
    }

    fn cell(&mut self, addr: i32) -> usize {
        if let Some(i) = self.cells.iter().position(|c| c.addr == addr) {
            return i;
        }
        let initial = self.push(Load(addr));
        self.cells.push(Cell {
            addr,
            initial,
            value: initial,
        });
        self.cells.len() - 1
    }

    fn add(&mut self, x: Id, y: Id) -> Id {
        match (self.constant(x), self.constant(y)) {
            (Some(0), _) => y,
            (_, Some(0)) => x,
            (Some(a), Some(b)) => self.push(Const(a.wrapping_add(b))),
            (Some(k), None) => self.push(AddImm(y, k)),
            (None, Some(k)) => self.push(AddImm(x, k)),
            _ => self.push(Add(x, y)),
        }
    }

    fn scale(&mut self, x: Id, k: u8) -> Id {
        match k {
            0 => 0,
            1 => x,
            _ => match self.constant(x) {
                Some(a) => self.push(Const(a.wrapping_mul(k))),
                None => self.push(Mul(x, k)),
            },
        }
    }

    fn greater(&mut self, x: Id, y: Id) -> Id {
        match (self.constant(x), self.constant(y)) {
            (Some(a), Some(b)) => self.push(Const(u8::from(a > b))),
            (Some(0), _) | (_, Some(255)) => 0,
            (_, Some(0)) => self.push(Nonzero(x)),
            _ => self.push(Greater(x, y)),
        }
    }

    fn charge(&mut self, id: Id, weight: i64) {
        if let Some(x) = self.constant(id) {
            self.fixed = self.fixed.wrapping_add((i64::from(x) * weight) as u64);
        } else {
            self.values[id].weight += weight;
        }
    }

    // Reserve value zero for the shared literal zero. The caller has
    // already excluded even-step loops and guarded both byte scratch cells.
    fn build(&mut self, prog: &Program, ops: &[Op], low: i32, high: i32) -> Option<()> {
        self.push(Const(0));
        for op in ops {
            let a = op.a;
            let i = self.cell(a);
            let x = self.cells[i].value;
            self.cells[i].value = 0;
            if op.tag != OP_ADD && self.constant(x) == Some(0) {
                continue;
            }
            match op.tag {
                OP_ADD => {
                    let y = self.push(Const(op.b as u8));
                    self.cells[i].value = self.add(x, y);
                }
                OP_CLEAR => self.charge(x, if op.aux == 0 { 2 } else { i64::from(op.aux) }),
                OP_LINEAR => {
                    let info = &prog.linear[op.b as usize];
                    if info.targets.len() > 4 || a + info.low < low || a + info.high > high {
                        return None;
                    }
                    let count = self.scale(x, info.factor);
                    self.charge(count, info.iter_weight as i64);
                    for &(off, amount) in &info.targets {
                        let j = self.cell(a + off);
                        let delta = self.scale(count, amount as u8);
                        self.cells[j].value = self.add(self.cells[j].value, delta);
                    }
                }
                OP_IF_CLEAR => {
                    if !(low..=high).contains(&(a + op.b)) {
                        return None;
                    }
                    let j = self.cell(a + op.b);
                    let y = self.cells[j].value;
                    let taken = self.greater(x, 0);
                    let after = if self.constant(y) == Some(0) {
                        0
                    } else {
                        self.push(KeepIfZero(x, y))
                    };
                    self.cells[j].value = after;
                    self.charge(taken, 3 + 2 * i64::from(op.b).abs());
                    self.charge(x, 2);
                    // Only a taken clear consumes y. The net charge
                    // 2*(y-after) is zero on the skipped path.
                    self.charge(y, 2);
                    self.charge(after, -2);
                }
                OP_BYTE => {
                    let info = &prog.byte[op.b as usize];
                    if a + info.low < low || a + info.high > high {
                        return None;
                    }
                    let j = self.cell(a + i32::from(info.operand));
                    let k = self.cell(a + i32::from(info.result));
                    let y = self.cells[j].value;
                    let z = self.cells[k].value;
                    let pair = i64::from(info.pair_cost);
                    let tail = i64::from(info.tail_cost);
                    if info.kind == 1 {
                        let q = self.push(Half(x));
                        let r = self.push(Bit(x));
                        self.cells[j].value = self.add(y, q);
                        self.cells[k].value = self.add(z, r);
                        // r = x - 2*q. Charging x and q lets successive
                        // halves share the cost of the intermediate byte.
                        self.charge(x, tail);
                        self.charge(q, pair - 2 * tail);
                    } else {
                        let taken = self.greater(x, y);
                        let pairs = match self.constant(taken) {
                            Some(0) => x,
                            Some(_) => y,
                            None => self.push(Min(x, y)),
                        };
                        let bit = u8::from(info.kind == 2);
                        let result = match (bit, self.constant(z)) {
                            _ if self.constant(taken) == Some(0) => z,
                            _ if self.constant(taken) == Some(1) => self.push(Const(bit)),
                            (1, Some(0)) => taken,
                            (_, Some(old)) if old == bit => z,
                            _ => {
                                let v = self.push(Const(bit));
                                self.push(Select(taken, v, z))
                            }
                        };
                        self.cells[j].value = if pairs == y {
                            0
                        } else {
                            self.push(Sub(y, pairs))
                        };
                        self.cells[k].value = result;
                        // The excess is x - pairs. On a tail, z is drained
                        // and replaced by bit, so z - result + bit = z.
                        self.charge(x, 2);
                        self.charge(pairs, pair - 2);
                        self.charge(taken, tail - 2 + 2 * i64::from(bit));
                        self.charge(z, 2);
                        self.charge(result, -2);
                    }
                }
                _ => return None,
            }
        }
        Some(())
    }

    /// Schedule stores and walk definitions backwards from both kinds
    /// of observable use, final cell contents and dynamic step counts.
    fn emit(&mut self, e: &mut Emitter, base: i32) -> Option<()> {
        let mut stores = Vec::new();
        let mut constants = Vec::new();
        for cell in &self.cells {
            let id = cell.value;
            if id == cell.initial {
                continue;
            }
            if let Some(value) = self.constant(id) {
                constants.push((cell.addr - base, value));
            } else {
                // Delay a write at least until the old byte has been read.
                let at = id.max(cell.initial);
                stores.push((at, id, cell.addr - base));
                self.values[id].last = self.values[id].last.max(at);
            }
        }
        stores.sort_unstable();
        let mut stores = stores.into_iter().peekable();
        for i in (0..self.values.len()).rev() {
            let v = &self.values[i];
            if v.last == 0 && v.weight == 0 {
                continue;
            }
            let expr = v.expr;
            let mut use_at = |id: Id| self.values[id].last = self.values[id].last.max(i);
            match expr {
                Load(_) | Const(_) => {}
                Nonzero(x) | Half(x) | Bit(x) | Mul(x, _) | AddImm(x, _) => use_at(x),
                KeepIfZero(x, y) | Add(x, y) | Sub(x, y) | Min(x, y) | Greater(x, y) => {
                    use_at(x);
                    use_at(y);
                }
                Select(x, y, z) => {
                    use_at(x);
                    use_at(y);
                    use_at(z);
                }
            }
        }
        self.emit_drains(e, base);
        const REGS: [u8; 6] = [1, 7, 8, 9, 10, 11];
        let mut busy = [0; 6];
        for i in 0..self.values.len() {
            let v = &self.values[i];
            if v.last != 0 || v.weight != 0 {
                // The first operand can be overwritten on its last use
                // when the instruction reads it before writing the result.
                let reuse = match v.expr {
                    Add(x, _)
                    | Sub(x, _)
                    | Half(x)
                    | Bit(x)
                    | Min(x, _)
                    | Mul(x, _)
                    | AddImm(x, _)
                        if self.values[x].last == i =>
                    {
                        Some(self.values[x].reg)
                    }
                    _ => None,
                };
                let slot = if let Some(r) = reuse {
                    REGS.iter().position(|&reg| reg == r)?
                } else {
                    busy.iter().position(|&last| last < i || last == 0)?
                };
                busy[slot] = v.last;
                let reg = REGS[slot];
                let weight = i32::try_from(v.weight).ok()?;
                self.emit_expr(e, base, v.expr, reg);
                self.values[i].reg = reg;
                if weight != 0 {
                    emit_weight(e, reg, weight);
                }
            }
            while let Some((_, id, off)) = stores.next_if(|&(at, _, _)| at == i) {
                let r = self.values[id].reg;
                e.idx_off(&[0x41 | (r >> 3) * 4, 0x88, 4 | (r & 7) << 3], off, None);
            }
        }
        constants.sort_unstable();
        let mut tail = constants.as_slice();
        while let Some(&(off, value)) = tail.first() {
            if tail.len() >= 4 && tail[3].0 as i64 - off as i64 == 3 {
                e.idx_off(&[0x41, 0xc7, 0x04], off, None);
                for &(_, b) in &tail[..4] {
                    e.emit(&[b]);
                }
                tail = &tail[4..];
            } else {
                e.store_imm8_r12_rdx_off(off, value);
                tail = &tail[1..];
            }
        }
        e.add_r14_imm(self.fixed);
        Some(())
    }

    fn emit_drains(&mut self, e: &mut Emitter, base: i32) {
        // Group initial bytes whose only remaining use is the cost of
        // draining them. Read them before the first store even if the
        // corresponding clears occur far apart in the instruction stream.
        let mut drains = Vec::new();
        for (id, v) in self.values.iter().enumerate() {
            if let Load(addr) = v.expr
                && v.last == 0
                && v.weight == 2
            {
                drains.push((addr - base, id));
            }
        }
        drains.sort_unstable();
        let mut pending = drains.as_slice();
        let mut groups = 0;
        while pending.len() >= 4 {
            let off = pending[0].0;
            let width = if pending.len() >= 8 && pending[7].0 as i64 - off as i64 == 7 {
                8
            } else if pending[3].0 as i64 - off as i64 == 3 {
                4
            } else {
                pending = &pending[1..];
                continue;
            };
            if groups == 0 {
                e.emit(&[0x66, 0x0f, 0xef, 0xc9]); // pxor xmm1, xmm1
            }
            let dst = if groups == 0 { 0 } else { 2 << 3 };
            if width == 8 {
                e.idx_off(&[0xf3, 0x41, 0x0f, 0x7e, 4 | dst], off, None);
            } else {
                e.idx_off(&[0x66, 0x41, 0x0f, 0x6e, 4 | dst], off, None);
            }
            e.emit(&[0x66, 0x0f, 0xf6, 0xc1 | dst]); // psadbw xmm0/2, xmm1
            if groups != 0 {
                e.emit(&[0x66, 0x0f, 0xfe, 0xc2]); // paddd xmm0, xmm2
            }
            groups += 1;
            for &(_, id) in &pending[..width] {
                self.values[id].weight = 0;
            }
            pending = &pending[width..];
        }
        if groups != 0 {
            e.emit(&[0x66, 0x0f, 0x7e, 0xc0]); // movd eax, xmm0
            emit_weight(e, 0, 2);
        }
    }

    fn emit_expr(&self, e: &mut Emitter, base: i32, expr: Expr, dst: u8) {
        let r = |x: Id| self.values[x].reg;
        let copy = |e: &mut Emitter, x: Id| {
            if dst != r(x) {
                rr(e, &[0x8b], dst, r(x));
            }
        };
        match expr {
            Load(addr) => e.idx_off(
                &[0x41 | (dst >> 3) * 4, 0x0f, 0xb6, 4 | (dst & 7) << 3],
                addr - base,
                None,
            ),
            Const(x) => {
                if x == 0 {
                    rr(e, &[0x33], dst, dst);
                } else {
                    if dst >= 8 {
                        e.emit(&[0x41]);
                    }
                    e.emit(&[0xb8 + (dst & 7)]);
                    e.i32(i32::from(x));
                }
            }
            Half(x) | Bit(x) => {
                copy(e, x);
                if dst >= 8 {
                    e.emit(&[0x41]);
                }
                if matches!(expr, Half(_)) {
                    e.emit(&[0xd1, 0xe8 | (dst & 7)]);
                } else {
                    e.emit(&[0x83, 0xe0 | (dst & 7), 1]);
                }
            }
            AddImm(x, k) => {
                copy(e, x);
                e.emit(&[0x40 | (dst >> 3), 0x80, 0xc0 | (dst & 7), k]);
            }
            Add(x, y) | Sub(x, y) => {
                copy(e, x);
                let opcode = if matches!(expr, Add(..)) { 0x02 } else { 0x2a };
                rr(e, &[opcode], dst, r(y));
            }
            Mul(x, k) => {
                rr(e, &[0x6b], dst, r(x));
                e.emit(&[k]);
                rr(e, &[0x0f, 0xb6], dst, dst);
            }
            Min(x, y) => {
                copy(e, x);
                rr(e, &[0x3b], r(x), r(y));
                rr(e, &[0x0f, 0x47], dst, r(y));
            }
            Nonzero(x) => {
                rr(e, &[0x33], dst, dst);
                rr(e, &[0x85], r(x), r(x));
                e.emit(&[0x40 | (dst >> 3), 0x0f, 0x95, 0xc0 | (dst & 7)]);
            }
            KeepIfZero(x, y) => {
                rr(e, &[0x33], dst, dst);
                rr(e, &[0x85], r(x), r(x));
                rr(e, &[0x0f, 0x44], dst, r(y));
            }
            Greater(x, y) => {
                rr(e, &[0x33], dst, dst);
                rr(e, &[0x3b], r(x), r(y));
                e.emit(&[0x40 | (dst >> 3), 0x0f, 0x97, 0xc0 | (dst & 7)]);
            }
            Select(test, yes, no) => {
                copy(e, no);
                rr(e, &[0x85], r(test), r(test));
                rr(e, &[0x0f, 0x45], dst, r(yes));
            }
        }
    }
}

/// Register operands in ModRM order. Always use REX so byte register 7 is DIL.
fn rr(e: &mut Emitter, opcode: &[u8], reg: u8, rm: u8) {
    e.emit(&[0x40 | (reg >> 3) * 4 | (rm >> 3)]);
    e.emit(opcode);
    e.emit(&[0xc0 | (reg & 7) << 3 | (rm & 7)]);
}

/// Add reg * weight to the 64-bit BF step counter. The product can be
/// negative when canceling an untaken cost. Clobbers RAX for multiplication.
pub(super) fn emit_weight(e: &mut Emitter, reg: u8, weight: i32) {
    if weight == 2 {
        e.emit(&[0x4d | (reg >> 3) * 2, 0x8d, 0x34, 0x46 | (reg & 7) << 3]); // lea r14,[r14+reg*2]
    } else {
        let rex = 0x48 | (reg >> 3);
        if let Ok(short) = i8::try_from(weight) {
            e.emit(&[rex, 0x6b, 0xc0 | (reg & 7), short as u8]);
        } else {
            e.emit(&[rex, 0x69, 0xc0 | (reg & 7)]);
            e.i32(weight);
        }
        e.emit(&[0x49, 0x01, 0xc6]); // add r14, rax
    }
}

pub(super) fn emit(
    e: &mut Emitter,
    prog: &Program,
    ops: &[Op],
    base: i32,
    low: i32,
    high: i32,
) -> bool {
    // Keep short runs on the simple emitter and bound the linear
    // searches in the local value table for unusually long runs.
    if !(10..=256).contains(&ops.len()) {
        return false;
    }
    let mut plan = Plan::default();
    let start = e.bytes.len();
    if plan
        .build(prog, ops, low, high)
        .and_then(|_| plan.emit(e, base))
        .is_none()
    {
        // No labels, jumps or cold stubs were emitted by this plan.
        e.bytes.truncate(start);
        return false;
    }
    true
}
