//! Native code for statically addressed operations in a verified word plan.
//!
//! RCX points to the compact word array, RDX to the dispatch count, and
//! R9 counts this invocation. RAX holds a word or the next Rust-side PC.
//! Only volatile registers are used. Return before I/O, variable indexing
//! or uncommon arithmetic. A call following a tape resize gets a fresh
//! base pointer. No guest byte is treated as machine code or a jump target.

use super::Instruction;
use crate::jit::exec_mem;

pub(super) struct Image {
    ptr: *mut u8,
    pub size: usize,
    offsets: Vec<usize>,
    slots: usize,
}

fn insn(buf: &mut Vec<u8>, prefix: &[u8], argument: u32) {
    buf.extend_from_slice(prefix);
    buf.extend_from_slice(&argument.to_le_bytes());
}

fn leave(buf: &mut Vec<u8>, pc: usize) {
    insn(buf, &[0xb8], pc as u32);
    buf.extend_from_slice(&[0x4c, 0x01, 0x0a, 0xc3]); // add [rdx],r9 / ret
}

impl Image {
    pub fn compile(code: &[Instruction], slots: usize) -> Option<Self> {
        if code.len() > 2_000_000 || slots > i32::MAX as usize / 4 {
            return None;
        }
        let mut buf = Vec::new();
        if !cfg!(windows) {
            // SysV (rdi,rsi,rdx) -> Windows (rcx,rdx,r8).
            buf.extend_from_slice(&[0x48, 0x89, 0xf9, 0x49, 0x89, 0xd0, 0x48, 0x89, 0xf2]);
        }
        buf.extend_from_slice(&[0x45, 0x31, 0xc9, 0x41, 0xff, 0xe0]); // xor r9d,r9d / jmp r8
        let mut offsets = Vec::with_capacity(code.len() + 1);
        let mut branches = Vec::new();
        for (pc, &Instruction { op, dst, src, imm }) in code.iter().enumerate() {
            offsets.push(buf.len());
            if !matches!(
                op,
                b'k' | b'a'
                    | b'A'
                    | b'O'
                    | b'X'
                    | b'~'
                    | b'G'
                    | b'H'
                    | b'I'
                    | b'='
                    | b'!'
                    | b'l'
                    | b'L'
                    | b'<'
                    | b'c'
                    | b'q'
                    | b'r'
                    | b'&'
                    | b'|'
                    | b'^'
                    | b's'
                    | b't'
                    | b'*'
                    | b'{'
                    | b'}'
                    | b'['
                    | b']'
                    | b'+'
                    | b'z'
            ) {
                leave(&mut buf, pc);
                continue;
            }
            if dst as usize >= slots {
                return None;
            }
            let d = dst * 4;
            buf.extend_from_slice(&[0x49, 0xff, 0xc1]); // inc r9
            match op {
                b'k' => {
                    insn(&mut buf, &[0xc7, 0x81], d);
                    buf.extend_from_slice(&imm.to_le_bytes());
                }
                b'a' | b'A' | b'O' | b'X' => {
                    let group = match op {
                        b'a' => 0,
                        b'A' => 4,
                        b'O' => 1,
                        _ => 6,
                    };
                    insn(&mut buf, &[0x81, 0x81 | group << 3], d);
                    buf.extend_from_slice(&imm.to_le_bytes());
                }
                b'~' => insn(&mut buf, &[0xf7, 0x91], d),
                b'G' | b'H' | b'I' => {
                    let group = match op {
                        b'G' => 4,
                        b'H' => 5,
                        _ => 7,
                    };
                    insn(&mut buf, &[0xc1, 0x81 | group << 3], d);
                    buf.push(imm as u8);
                }
                b'+' | b'z' => {
                    if src > 24 {
                        return None;
                    }
                    insn(
                        &mut buf,
                        &[if op == b'+' { 0x80 } else { 0xc6 }, 0x81],
                        d + src / 8,
                    );
                    buf.push(if op == b'+' { imm as u8 } else { 0 });
                }
                b'{' | b'}' | b'[' | b']' => {
                    let byte = matches!(op, b'{' | b'}');
                    if byte && src > 24 {
                        return None;
                    }
                    let field = if byte { d + src / 8 } else { d };
                    insn(&mut buf, &[if byte { 0x80 } else { 0x83 }, 0xb9], field);
                    let cc = if matches!(op, b'{' | b'[') {
                        0x84
                    } else {
                        0x85
                    };
                    insn(&mut buf, &[0, 0x0f, cc], 0);
                    branches.push((buf.len(), imm as usize));
                }
                _ => {
                    if src as usize >= slots {
                        return None;
                    }
                    let s = src * 4;
                    match op {
                        b'=' | b'!' | b'l' | b'L' | b'<' => {
                            buf.extend_from_slice(&[0x31, 0xc0]); // xor eax,eax
                            if op == b'<' {
                                if imm >> 8 > 3 {
                                    return None;
                                }
                                insn(&mut buf, &[0x80, 0xb9], s + (imm >> 8));
                                buf.push(imm as u8);
                            } else {
                                insn(&mut buf, &[0x81, 0xb9], s);
                                buf.extend_from_slice(&imm.to_le_bytes());
                            }
                            let cc = if matches!(op, b'=' | b'!') {
                                0x94
                            } else {
                                0x92
                            };
                            buf.extend_from_slice(&[0x0f, cc, 0xc0]); // sete / setb al
                        }
                        b'c' => {
                            insn(&mut buf, &[0x8b, 0x81], s);
                            if imm >> 4 != 0 {
                                buf.extend_from_slice(&[0xc1, 0xe8, (imm >> 4) as u8 * 8]);
                            }
                            if imm & 15 != 15 {
                                insn(&mut buf, &[0x25], super::copy_mask(imm));
                            }
                        }
                        b's' | b't' => {
                            insn(&mut buf, &[0x8b, 0x81], d);
                            insn(&mut buf, &[0x3b, 0x81], s);
                            let cc = if op == b's' { 0x9c } else { 0x92 };
                            buf.extend_from_slice(&[0x0f, cc, 0xc0, 0x0f, 0xb6, 0xc0]);
                        }
                        b'*' => {
                            insn(&mut buf, &[0x8b, 0x81], d);
                            insn(&mut buf, &[0x0f, 0xaf, 0x81], s);
                        }
                        _ => {
                            let opcode = match op {
                                b'q' => 0x01,
                                b'r' => 0x29,
                                b'&' => 0x21,
                                b'|' => 0x09,
                                b'^' => 0x31,
                                _ => return None,
                            };
                            insn(&mut buf, &[0x8b, 0x81], s);
                            insn(&mut buf, &[opcode, 0x81], d);
                            continue;
                        }
                    }
                    insn(&mut buf, &[0x89, 0x81], d); // mov [rcx+d],eax
                }
            }
        }
        offsets.push(buf.len());
        leave(&mut buf, code.len());
        for (end, target) in branches {
            let delta = i32::try_from(*offsets.get(target)? as i64 - end as i64).ok()?;
            buf[end - 4..end].copy_from_slice(&delta.to_le_bytes());
        }
        let ptr = exec_mem::alloc_exec(&buf)?;
        Some(Self {
            ptr,
            size: buf.len(),
            offsets,
            slots,
        })
    }

    pub fn resume(&self, pc: usize, mem: &mut [u32], dispatched: &mut u64) -> usize {
        assert!(mem.len() >= self.slots);
        let offset = self.offsets[pc];
        // SAFETY: compile checked every memory operand against slots and
        // resolved every branch to an instruction boundary. The executable
        // allocation and both exclusive borrows outlive this call.
        unsafe {
            let run: unsafe extern "C" fn(*mut u32, *mut u64, *const u8) -> u32 =
                std::mem::transmute(self.ptr);
            run(mem.as_mut_ptr(), dispatched, self.ptr.add(offset)) as usize
        }
    }
}

impl Drop for Image {
    fn drop(&mut self) {
        exec_mem::free_exec(self.ptr, self.size);
    }
}
