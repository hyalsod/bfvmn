#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a self-contained "Brainfuck compilation explain" HTML report.

The pipeline is deterministic: same C source -> same assembly -> same
stage1 -> same BF. Merges s1_to_bf segment ownership and details with the
rvasm instruction list to explain the generated BF piece by piece:
top-level parts (init, dispatch, basic blocks, memory services, syscall
engine), segments per RV32I instruction/guard/synthetic code, and per-segment
BF preview, assembly semantics, stage1 micro-ops and source lines.
Usually invoked via compiler.py --explain; see write_explain().
"""

from __future__ import annotations

import bisect
import html
import re
from pathlib import Path

from asm_heatmap import _func_for, _function_table, _json_for_script

_INSN_RE = re.compile(r"^insn:0x([0-9a-fA-F]+)$")
_GUARD_RE = re.compile(r"^guard:0x([0-9a-fA-F]+)$")

BF_CHARS = "+-<>[].,"

# Chinese meanings of stage1 opcodes (hover tooltips for micro-op labels)
OP_HELP = {
    "+": "当前 32 位单元加 1",
    "-": "当前 32 位单元减 1",
    ">": "指针右移（编译期常量，不生成 BF）",
    "<": "指针左移（编译期常量，不生成 BF）",
    "k": "置 32 位立即数",
    "a": "加立即数",
    "b": "减立即数",
    "A": "与立即数",
    "O": "或立即数",
    "X": "异或立即数",
    "~": "按位取反",
    "L": "无符号比较 < 立即数",
    "J": "有符号比较 < 立即数",
    "G": "左移立即数",
    "H": "逻辑右移立即数",
    "I": "算术右移立即数",
    "q": "当前单元 += 另一单元",
    "r": "当前单元 -= 另一单元",
    "&": "按位与",
    "|": "按位或",
    "^": "按位异或",
    "*": "32×32 乘法（低 32 位）",
    "u": "乘法高 32 位",
    "d": "无符号除法",
    "e": "无符号取余",
    "s": "有符号比较（<）",
    "t": "无符号比较（<）",
    "c": "复制单元（C = O）",
    "w": "写回单元（O = C）",
    "x": "交换两单元",
    "z": "清零单元",
    "[": "循环开始（当前单元非零则进入）",
    "]": "循环结束（当前单元非零则回跳）",
    ".": "输出当前单元最低字节",
    ",": "读入一个字节到当前单元",
}

PART_DESCS = {
    "init": ("程序初始化：把 x0 置 0、ra 设为哨兵地址（避免 ret 跳回地址 0 造成死循环）、"
             "sp 指向模拟 RAM 顶端，并把镜像中的静态数据写入对应 RAM 单元。"),
    "dispatch_head": ("外层分派循环入口：以 RUN（stage1 tape1 第 52 格）为条件进入循环；"
                      "每轮按顺序检查各基本块守卫，NEXT 匹配哪个块就执行哪个块。"),
    "dispatch_tail": ("外层分派循环回边：检查完所有基本块与共享服务后回跳，重新以 RUN 为条件"
                      "决定是否继续；halt 清零 RUN 时循环退出。"),
    "block": ("基本块分派守卫与块体：先计算 NEXT == 块号 的布尔标志，成立则清零守卫并执行块内"
              "每条 RV32I 指令对应的 stage1/BF 代码；否则跳过整个块体。"),
    "mem_load": ("共享动态读服务：当 load 的运行时地址无法在编译期确定时，由基本块末尾跳转至此；"
                 "服务枚举 RAM 单元匹配地址并返回 32 位字。"),
    "mem_store": ("共享动态写服务：当 store 的运行时地址无法在编译期确定时，由基本块末尾跳转至此；"
                  "服务枚举 RAM 单元匹配地址并写入 32 位字。"),
    "linux_service": ("Linux RV32 系统调用引擎：按 a7 调用号与 a0–a2 参数分派到 BFSC1 系统调用"
                      "通道（如 read/write/exit 等），并把返回值写回 a0。"),
    "code": "汇编代码片段（未归入基本块守卫区域的指令代码）。",
}

SEG_SHORT_DESC = {
    "init": "设置 x0/ra/sp 并装载镜像静态数据",
    "dispatch": "外层分派循环条件 / 回边",
    "mem_load": "运行时动态地址的 32 位读服务",
    "mem_store": "运行时动态地址的 32 位写服务",
    "linux_service": "Linux RV32 系统调用分派引擎",
}


def _mem_operand(opnd: str):
    m = re.match(r"^(.*?)\(([^)]+)\)$", opnd.strip())
    if not m:
        return None
    off = m.group(1).strip() or "0"
    return off, m.group(2).strip()


def _describe_mem_access(mnem: str, ops: list[str]) -> str | None:
    if mnem in ("lb", "lh", "lw", "lbu", "lhu") and len(ops) == 2:
        mo = _mem_operand(ops[1])
        if mo is None:
            return None
        off, base = mo
        width = {"lb": "8 位有符号字节", "lh": "16 位有符号半字",
                 "lw": "32 位字", "lbu": "8 位无符号字节",
                 "lhu": "16 位无符号半字"}[mnem]
        addr = f"[{base}]" if off == "0" else f"[{base} + {off}]"
        return f"{ops[0]} = 从内存 {addr} 读取{width}"
    if mnem in ("sb", "sh", "sw") and len(ops) == 2:
        mo = _mem_operand(ops[1])
        if mo is None:
            return None
        off, base = mo
        width = {"sb": "8 位字节", "sh": "16 位半字", "sw": "32 位字"}[mnem]
        addr = f"[{base}]" if off == "0" else f"[{base} + {off}]"
        return f"向内存 {addr} 写入 {ops[0]}（{width}）"
    return None


def describe_rv32(text: str) -> str:
    """Return a Chinese semantic description for RV32I (plus M extension and common pseudo-instructions) text."""
    raw = (text or "").replace("\t", " ").strip()
    if not raw:
        return ""
    bits = raw.split(None, 1)
    mnem = bits[0].lower()
    rest = bits[1].strip() if len(bits) > 1 else ""
    ops = [x.strip() for x in rest.split(",")] if rest else []

    def op(i: int) -> str:
        return ops[i] if i < len(ops) else "?"

    mem = _describe_mem_access(mnem, ops)
    if mem:
        return mem

    if mnem == "lui" and len(ops) >= 2:
        return f"{op(0)} = {op(1)} << 12（装入高位立即数，低 12 位清零）"
    if mnem == "auipc" and len(ops) >= 2:
        return f"{op(0)} = PC + ({op(1)} << 12)（把 PC 相对高位地址装入寄存器）"
    if mnem == "jal" and len(ops) >= 2:
        return f"{op(0)} = 返回地址（PC+4），并跳转到 {op(1)}"
    if mnem == "jalr" and len(ops) >= 2:
        mo = _mem_operand(op(1))
        if mo:
            off, base = mo
            target = base if off == "0" else f"{base} + {off}"
            return f"{op(0)} = 返回地址（PC+4），并跳转到 {target}"
        return f"{op(0)} = 返回地址（PC+4），并跳转到 {op(1)}"

    branches = {
        "beq": "==", "bne": "!=", "blt": "<（有符号）", "bge": ">=（有符号）",
        "bltu": "<（无符号）", "bgeu": ">=（无符号）",
    }
    if mnem in branches and len(ops) >= 3:
        return f"若 {op(0)} {branches[mnem]} {op(1)}，则跳转到 {op(2)}（否则顺序执行）"

    imm_arith = {
        "addi": ("+", "32 位加立即数"), "slti": ("<", "有符号比较 < 立即数"),
        "sltiu": ("<", "无符号比较 < 立即数"), "xori": ("^", "异或立即数"),
        "ori": ("|", "或立即数"), "andi": ("&", "与立即数"),
    }
    if mnem in imm_arith and len(ops) >= 3:
        sym, note = imm_arith[mnem]
        return f"{op(0)} = {op(1)} {sym} {op(2)}（{note}）"
    if mnem in ("slli", "srli", "srai") and len(ops) >= 3:
        kind = {"slli": "逻辑左移", "srli": "逻辑右移", "srai": "算术右移"}[mnem]
        return f"{op(0)} = {op(1)} {kind} {op(2)} 位"
    if mnem == "addi" and len(ops) >= 2:
        return f"{op(0)} = {op(1)} + 立即数"

    reg_arith = {
        "add": ("+", "32 位加法"), "sub": ("-", "32 位减法"),
        "sll": ("<<", "逻辑左移"), "slt": ("<", "有符号比较"),
        "sltu": ("<", "无符号比较"), "xor": ("^", "按位异或"),
        "srl": (">>", "逻辑右移"), "sra": (">>", "算术右移"),
        "or": ("|", "按位或"), "and": ("&", "按位与"),
    }
    if mnem in reg_arith and len(ops) >= 3:
        sym, note = reg_arith[mnem]
        return f"{op(0)} = {op(1)} {sym} {op(2)}（{note}）"
    m_ext = {
        "mul": ("*", "低 32 位乘法（RV32M）"),
        "mulh": ("*", "有符号×有符号高 32 位（RV32M）"),
        "mulhsu": ("*", "有符号×无符号高 32 位（RV32M）"),
        "mulhu": ("*", "无符号×无符号高 32 位（RV32M）"),
        "div": ("/", "有符号除法（RV32M）"),
        "divu": ("/", "无符号除法（RV32M）"),
        "rem": ("%", "有符号取余（RV32M）"),
        "remu": ("%", "无符号取余（RV32M）"),
    }
    if mnem in m_ext and len(ops) >= 3:
        sym, note = m_ext[mnem]
        return f"{op(0)} = {op(1)} {sym} {op(2)}（{note}）"

    pseudo = {
        "nop": "空操作（addi x0, x0, 0）",
        "ret": "函数返回：跳转到 ra 保存的返回地址",
        "ecall": "环境调用：本编译链中用于退出程序 / 触发 Linux 系统调用",
        "ebreak": "断点陷阱",
    }
    if mnem in pseudo:
        return pseudo[mnem]
    if mnem == "mv" and len(ops) >= 2:
        return f"{op(0)} = {op(1)}（寄存器复制）"
    if mnem == "li" and len(ops) >= 2:
        return f"{op(0)} = 立即数 {op(1)}"
    if mnem == "not" and len(ops) >= 2:
        return f"{op(0)} = ~{op(1)}（按位取反）"
    if mnem == "neg" and len(ops) >= 2:
        return f"{op(0)} = -{op(1)}（取负）"
    if mnem in ("seqz", "snez", "sltz", "sgtz") and len(ops) >= 2:
        cond = {"seqz": "== 0", "snez": "!= 0", "sltz": "< 0", "sgtz": "> 0"}[mnem]
        return f"{op(0)} = ({op(1)} {cond}) ? 1 : 0"
    if mnem in ("bgt", "ble", "bgtu", "bleu") and len(ops) >= 3:
        rel = {"bgt": ">（有符号）", "ble": "<=（有符号）",
               "bgtu": ">（无符号）", "bleu": "<=（无符号）"}[mnem]
        return f"若 {op(0)} {rel} {op(1)}，则跳转到 {op(2)}（否则顺序执行）"
    if mnem in ("beqz", "bnez", "blez", "bgez", "bltz", "bgtz") and len(ops) >= 2:
        cond = {"beqz": "== 0", "bnez": "!= 0", "blez": "<= 0",
                "bgez": ">= 0", "bltz": "< 0", "bgtz": "> 0"}[mnem]
        return f"若 {op(0)} {cond}，则跳转到 {op(1)}"
    if mnem in ("j", "tail") and ops:
        return f"无条件跳转到 {op(0)}" + ("（尾调用）" if mnem == "tail" else "")
    if mnem == "jr" and ops:
        return f"跳转到寄存器 {op(0)} 保存的地址"
    if mnem in ("call",) and ops:
        return f"调用 {op(0)}：把返回地址写入 ra 并跳转"
    if mnem.startswith("fence"):
        return "内存屏障（单核顺序执行环境下无额外动作）"
    if mnem in ("csrr", "csrw", "csrrw", "csrrs", "csrrc") or mnem.startswith("csr"):
        return "控制状态寄存器访问"
    return ""


def _s1_preview(lines: list[str], lo: int, hi: int,
                max_head: int = 4, max_tail: int = 2,
                width: int = 220) -> tuple[list[str], bool, int]:
    total = len(lines)
    if total == 0:
        return [], False, 0
    lo_i = max(0, min(total - 1, lo - 1))
    hi_i = max(lo_i, min(total - 1, hi - 1))
    chunk = lines[lo_i:hi_i + 1]
    if len(chunk) <= max_head + max_tail + 1:
        sel = chunk
        more = False
    else:
        sel = chunk[:max_head] + ["…"] + chunk[-max_tail:]
        more = True
    out: list[str] = []
    for x in sel:
        if x == "…":
            out.append(x)
            continue
        x = x.expandtabs(4)
        if len(x) > width:
            x = x[:width] + "…"
        out.append(x)
    return out, more, len(chunk)


def _resolve_owner(owner: str, insn_by_addr: dict, find_insn, funcs) -> dict:
    m = _INSN_RE.match(owner)
    if m:
        addr = int(m.group(1), 16)
        it = insn_by_addr.get(addr)
        if it is None:
            # Second machine word of a pseudo-instruction (e.g. call expands
            # to auipc+jalr): attribute it to the entry containing this address.
            it = find_insn(addr) if find_insn is not None else None
        if it is not None:
            iaddr = int(it["addr"])
            asm = it.get("text", "")
            return {
                "kind": "insn", "addr": iaddr, "addr_hex": f"0x{iaddr:08x}",
                "asm": asm, "label": asm, "line": int(it.get("line", 0)),
                "symbol": _func_for(iaddr, funcs),
                "insn_desc": describe_rv32(asm),
            }
        return {
            "kind": "other", "addr": addr, "addr_hex": f"0x{addr:08x}",
            "asm": "", "label": f"未列出的代码地址 0x{addr:08x}",
            "line": None, "symbol": _func_for(addr, funcs), "insn_desc": "",
        }
    gm = _GUARD_RE.match(owner)
    if gm:
        addr = int(gm.group(1), 16)
        return {
            "kind": "guard", "addr": addr, "addr_hex": f"0x{addr:08x}",
            "asm": "", "label": f"基本块守卫 0x{addr:08x}", "line": None,
            "symbol": _func_for(addr, funcs), "insn_desc": "",
        }
    special = {
        "init": ("init", "初始化与内存装载"),
        "dispatch": ("dispatch", "外层分派循环"),
        "mem:load": ("mem_load", "动态读服务（共享）"),
        "mem:store": ("mem_store", "动态写服务（共享）"),
        "linux:service": ("linux_service", "Linux 系统调用服务引擎"),
    }
    if owner in special:
        kind, label = special[owner]
        return {"kind": kind, "addr": None, "addr_hex": None, "asm": "",
                "label": label, "line": None, "symbol": "", "insn_desc": ""}
    return {"kind": "other", "addr": None, "addr_hex": None, "asm": "",
            "label": owner, "line": None, "symbol": "", "insn_desc": ""}


def _short_desc(seg: dict) -> str:
    if seg["kind"] == "insn":
        return seg["insn_desc"] or "RV32I 汇编指令"
    if seg["kind"] == "guard":
        addr = seg.get("addr_hex") or "0x00000000"
        return f"NEXT == 块号时进入基本块 {addr}"
    return SEG_SHORT_DESC.get(seg["kind"], seg["label"])


def build_explain_model(*, source, program, entry, arch, ram_bytes,
                        linux_syscalls, bf_commands, bf_counts,
                        compressed_size, segments, details, instructions,
                        symbols, sections, s1_lines) -> dict:
    """Build the JSON-serializable model rendered directly by the frontend."""
    if len(segments) != len(details):
        raise ValueError(
            f"BF 片段数 {len(segments)} 与解释明细数 {len(details)} 不一致")
    expected = 0
    for i, (s, e, _owner) in enumerate(segments):
        if e <= s:
            raise ValueError(f"第 {i} 个 BF 片段长度非法：{s}..{e}")
        if s != expected:
            raise ValueError(
                f"BF 片段覆盖不连续：期望从 {expected} 开始，实际 {s}")
        expected = e
        d = details[i]
        if d["start"] != s or d["end"] != e or d["owner"] != _owner:
            raise ValueError(f"第 {i} 个 BF 片段的解释明细与区间不一致")
    if expected != bf_commands:
        raise ValueError(
            f"BF 片段总长 {expected} 与程序 BF 指令数 {bf_commands} 不一致")

    instructions = sorted(instructions or [],
                          key=lambda x: (int(x["addr"]), int(x.get("line", 0))))
    insn_by_addr = {int(it["addr"]): it for it in instructions}
    insn_starts = [int(it["addr"]) for it in instructions]

    def find_insn(addr: int):
        i = bisect.bisect_right(insn_starts, addr) - 1
        if i >= 0:
            it = instructions[i]
            start = int(it["addr"])
            if start <= addr < start + max(4, int(it.get("size", 4))):
                return it
        return None

    funcs = _function_table(symbols or {}, sections)

    segs: list[dict] = []
    for i, ((s, e, owner), det) in enumerate(zip(segments, details)):
        info = _resolve_owner(owner, insn_by_addr, find_insn, funcs)
        lo, hi = det["line_lo"], det["line_hi"]
        preview, more, nlines = _s1_preview(s1_lines, lo, hi)
        ops = [[k, v] for k, v in sorted(det["ops"].items(),
                                          key=lambda kv: (-kv[1], kv[0]))]
        head = det["head"][:TranslatorPreviewLimit]
        seg = {
            "id": i,
            "owner": owner,
            "start": int(s),
            "end": int(e),
            "chars": int(e - s),
            "kind": info["kind"],
            "label": info["label"],
            "asm": info["asm"],
            "addr_hex": info["addr_hex"],
            "line": info["line"],
            "symbol": info["symbol"],
            "insn_desc": info["insn_desc"],
            "bf_preview": head,
            "bf_truncated": (e - s) > len(head),
            "s1": {
                "n_ops": int(det["n_ops"]),
                "ops": ops,
                "line_lo": int(lo),
                "line_hi": int(hi),
                "n_lines": int(nlines),
                "preview": preview,
                "more": bool(more),
            },
        }
        seg["desc"] = _short_desc(seg)
        seg["part_id"] = -1
        segs.append(seg)

    # ---- Top-level parts: group consecutive segments by BF order into init / dispatch / block / service ----
    parts: list[dict] = []
    current = None
    code_seen = False
    current_block_addr = None

    def new_part(kind: str, label: str, desc: str, addr_hex=None,
                 symbol: str = "") -> dict:
        p = {
            "id": len(parts), "kind": kind, "label": label, "desc": desc,
            "addr_hex": addr_hex, "symbol": symbol,
            "start": None, "end": None, "chars": 0,
            "seg_ids": [], "n_insn": 0, "n_guard": 0, "n_s1": 0,
        }
        parts.append(p)
        return p

    for seg in segs:
        kind = seg["kind"]
        if kind == "insn":
            if current is None or current["kind"] not in ("block", "code"):
                current = new_part("code", "汇编代码", PART_DESCS["code"])
            code_seen = True
        elif kind == "guard":
            addr = seg.get("addr_hex") or ""
            if (current is not None and current["kind"] == "block"
                    and current_block_addr == addr):
                pass
            else:
                current = new_part(
                    "block", f"基本块 {addr}",
                    f"基本块 {addr} 的分派守卫与块体。" + PART_DESCS["block"],
                    addr_hex=addr, symbol=seg.get("symbol", ""))
                current_block_addr = addr
            code_seen = True
        elif kind == "init":
            if current is None or current["kind"] != "init":
                current = new_part("init", "初始化与内存装载",
                                   PART_DESCS["init"])
        elif kind == "dispatch":
            pkind = "dispatch_tail" if code_seen else "dispatch_head"
            if current is None or current["kind"] not in (
                    "dispatch_head", "dispatch_tail"):
                current = new_part(
                    pkind,
                    "外层分派循环（回边）" if pkind == "dispatch_tail"
                    else "外层分派循环（入口）",
                    PART_DESCS[pkind])
        elif kind in ("mem_load", "mem_store", "linux_service"):
            if current is None or current["kind"] != kind:
                label = {"mem_load": "动态读服务（共享）",
                         "mem_store": "动态写服务（共享）",
                         "linux_service": "Linux 系统调用服务引擎"}[kind]
                current = new_part(kind, label, PART_DESCS[kind])
            code_seen = True
        else:
            if current is None or current["kind"] != "other":
                current = new_part("other", seg["label"], seg["owner"])

        if current["start"] is None:
            current["start"] = seg["start"]
        current["end"] = seg["end"]
        current["chars"] += seg["chars"]
        current["seg_ids"].append(seg["id"])
        seg["part_id"] = current["id"]
        if kind == "insn":
            current["n_insn"] += 1
        elif kind == "guard":
            current["n_guard"] += 1
        current["n_s1"] += seg["s1"]["n_ops"]

    # Block part symbol: may be filled from later instructions (guard is at block start and usually already has a function)
    for p in parts:
        p["pct"] = (p["chars"] / bf_commands * 100.0) if bf_commands else 0.0
        if p["kind"] == "block" and not p["symbol"]:
            for sid in p["seg_ids"]:
                if segs[sid].get("symbol"):
                    p["symbol"] = segs[sid]["symbol"]
                    break

    # ---- Function summary ----
    func_order: list[str] = []
    func_map: dict[str, dict] = {}
    for seg in segs:
        if seg["kind"] != "insn":
            continue
        name = seg["symbol"] or "(未命名)"
        f = func_map.get(name)
        if f is None:
            f = {"name": name, "insns": 0, "chars": 0, "s1_ops": 0,
                 "first_part": seg["part_id"], "addrs": set()}
            func_map[name] = f
            func_order.append(name)
        if seg.get("addr_hex"):
            if seg["addr_hex"] not in f["addrs"]:
                f["addrs"].add(seg["addr_hex"])
                f["insns"] += 1
        else:
            f["insns"] += 1
        f["chars"] += seg["chars"]
        f["s1_ops"] += seg["s1"]["n_ops"]
    functions = []
    for name in func_order:
        f = func_map[name]
        functions.append({
            "name": name,
            "insns": f["insns"],
            "chars": f["chars"],
            "s1_ops": f["s1_ops"],
            "first_part": f["first_part"],
            "pct": (f["chars"] / bf_commands * 100.0) if bf_commands else 0.0,
        })

    # ---- Global stage1 op summary ----
    op_totals: dict[str, int] = {}
    for seg in segs:
        for k, v in seg["s1"]["ops"]:
            op_totals[k] = op_totals.get(k, 0) + v
    stage1_top = [[k, v] for k, v in sorted(
        op_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:12]]
    total_s1_ops = sum(op_totals.values())
    insn_addrs = {seg["addr_hex"] for seg in segs
                  if seg["kind"] == "insn" and seg.get("addr_hex")}
    insn_segments = sum(1 for seg in segs if seg["kind"] == "insn")
    asm_insns = len(insn_addrs) if insn_addrs else insn_segments
    counts = {ch: int(bf_counts.get(ch, 0)) for ch in BF_CHARS} \
        if bf_counts else {ch: 0 for ch in BF_CHARS}
    if not bf_counts:
        # Fallback: without character counts, keep totals consistent
        counts = {ch: 0 for ch in BF_CHARS}

    return {
        "source": str(source),
        "program": str(program),
        "entry": entry or "",
        "arch": arch,
        "ram_bytes": int(ram_bytes),
        "linux_syscalls": bool(linux_syscalls),
        "format": "bfc" if compressed_size is not None else "bf",
        "compressed_size": int(compressed_size) if compressed_size is not None else None,
        "bf_commands": int(bf_commands),
        "bf_counts": counts,
        "s1_lines": int(len(s1_lines)),
        "stats": {
            "segments": len(segs),
            "parts": len(parts),
            "asm_insns": asm_insns,
            "insn_segments": insn_segments,
            "image_insns": len(instructions),
            "stage1_ops": int(total_s1_ops),
        },
        "op_help": OP_HELP,
        "stage1_top": stage1_top,
        "parts": parts,
        "segments": segs,
        "functions": functions,
    }


# Mirror of s1_to_bf.Translator.PREVIEW_CHARS (avoids circular import)
TranslatorPreviewLimit = 160


def write_explain(*, out_path: Path, **kwargs) -> Path:
    model = build_explain_model(**kwargs)
    out_path = Path(out_path)
    if out_path.parent:
        out_path.parent.mkdir(parents=True, exist_ok=True)
    title = f"{Path(model['source']).name} · BF 编译解释"
    page = (_HTML_TEMPLATE
            .replace("__TITLE__", html.escape(title))
            .replace("__DATA_JSON__", _json_for_script(model)))
    out_path.write_text(page, encoding="utf-8")
    return out_path


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{
  --bg:#070d19; --panel:#0e1729; --panel-2:#142238; --line:rgba(148,163,184,.16);
  --text:#e7eefb; --muted:#93a4bd; --faint:#64748b;
  --accent:#38bdf8; --accent-2:#7dd3fc; --warm:#ffb020;
  --mono:"Cascadia Mono","JetBrains Mono","SFMono-Regular",Consolas,monospace;
  --sans:"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);font-family:var(--sans);font-size:14px}
body{background:
  radial-gradient(1100px 520px at 12% -10%, rgba(56,189,248,.10), transparent 60%),
  radial-gradient(900px 480px at 95% 0%, rgba(255,176,32,.07), transparent 60%),
  var(--bg);}
.page{max-width:1600px;margin:0 auto;padding:26px 26px 48px}
.hero{display:flex;gap:24px;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;margin-bottom:18px}
.eyebrow{font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:var(--accent-2);font-weight:700}
h1{font-size:26px;margin:6px 0 8px;font-weight:700;letter-spacing:.2px}
.meta{color:var(--muted);display:flex;flex-wrap:wrap;gap:8px 16px;font-size:12.5px}
.meta code{font-family:var(--mono);color:#cbd5e1;background:rgba(148,163,184,.10);padding:1px 6px;border-radius:5px}
.cards{display:grid;grid-template-columns:repeat(4,minmax(136px,1fr));gap:10px;min-width:min(660px,100%)}
.card{background:linear-gradient(180deg,rgba(20,33,56,.92),rgba(15,24,43,.92));border:1px solid var(--line);border-radius:12px;padding:12px 14px;box-shadow:0 10px 30px rgba(0,0,0,.18)}
.card .k{font-size:11px;color:var(--muted);letter-spacing:.04em}
.card .v{font-family:var(--mono);font-size:18px;font-weight:700;margin-top:4px;color:#f8fafc;word-break:break-all}
.card .s{font-size:11px;color:var(--faint);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.panel{background:rgba(15,24,43,.86);border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:0 14px 40px rgba(0,0,0,.20);margin-bottom:14px}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line);background:rgba(20,33,56,.65)}
.panel-title{font-weight:700;font-size:14px;letter-spacing:.02em}
.panel-sub{color:var(--muted);font-size:11.5px}
.guide-grid{display:grid;grid-template-columns:1.15fr 1fr 1fr;gap:18px;padding:16px}
.guide-col h3{margin:0 0 8px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--accent-2)}
.guide-col p{margin:0 0 8px;color:#cbd5e1;font-size:12.5px;line-height:1.7}
.facts{margin:0;padding-left:18px;color:var(--muted);font-size:12px;line-height:1.85}
.facts b{color:#e2e8f0;font-family:var(--mono);font-weight:600}
.counts{display:flex;flex-direction:column;gap:6px}
.cnt{display:grid;grid-template-columns:16px minmax(96px,1fr) 88px 68px;gap:8px;align-items:center;font-size:11.5px}
.cnt .ch{font-family:var(--mono);font-weight:700;font-size:14px;text-align:center}
.cnt .bar{height:6px;background:rgba(148,163,184,.12);border-radius:99px;overflow:hidden}
.cnt .bar>i{display:block;height:100%;border-radius:99px}
.cnt .num{font-family:var(--mono);color:#cbd5e1;white-space:nowrap;text-align:right}
.cnt .lbl{color:var(--muted);font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.legend-kinds{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 10px}
.legend-kinds span{display:inline-flex;align-items:center;gap:5px;font-size:11px;color:#cbd5e1;background:rgba(148,163,184,.08);border:1px solid var(--line);border-radius:999px;padding:2px 8px}
.legend-kinds i{width:8px;height:8px;border-radius:2px;display:inline-block}
.topops{display:flex;flex-wrap:wrap;gap:5px}
.topops .opchip{font-size:10.5px}
.struct-bar-wrap{position:relative;padding:14px 16px 10px}
.struct-bar{display:flex;height:30px;border-radius:8px;overflow:hidden;border:1px solid rgba(148,163,184,.20);background:#0a1222}
.bar-seg{cursor:pointer;min-width:3px;transition:filter .12s ease;filter:saturate(.9)}
.bar-seg:hover{filter:brightness(1.25) saturate(1.2)}
.bar-seg.selected{filter:brightness(1.35)}
.tip{position:absolute;pointer-events:none;display:none;max-width:320px;background:rgba(8,14,27,.97);border:1px solid rgba(125,211,252,.35);border-radius:9px;padding:8px 10px;font-size:11.5px;line-height:1.55;box-shadow:0 10px 30px rgba(0,0,0,.45);z-index:30;color:#e2e8f0}
.tip b{font-family:var(--mono);color:#f8fafc}
.part-table-scroll{max-height:280px;overflow:auto}
.part-table,.func-table{width:100%;border-collapse:collapse}
.part-table th,.func-table th{font-size:10.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--faint);font-weight:600;text-align:left;padding:8px 12px;border-bottom:1px solid var(--line);white-space:nowrap;position:sticky;top:0;background:#0f182b;z-index:2}
.part-table th.num,.func-table th.num{text-align:right}
.part-table td,.func-table td{padding:7px 12px;border-bottom:1px solid rgba(148,163,184,.06);font-size:12px;vertical-align:middle}
.part-table td.num,.func-table td.num{text-align:right;font-family:var(--mono);white-space:nowrap}
.part-table tbody tr,.func-table tbody tr{cursor:pointer}
.part-table tbody tr:hover,.func-table tbody tr:hover{background:rgba(56,189,248,.06)}
.part-table .p-label{display:flex;flex-direction:column;gap:1px}
.part-table .p-label b{font-weight:600;color:#e2e8f0;font-family:var(--mono);font-size:11.5px}
.part-table .p-label span{font-size:10.5px;color:var(--faint)}
.part-table .p-desc{color:var(--muted);font-size:11.5px;max-width:420px;line-height:1.5}
.kind{display:inline-block;font-size:10.5px;padding:2px 8px;border-radius:999px;border:1px solid var(--line);color:#cbd5e1;background:rgba(148,163,184,.08);white-space:nowrap}
.toolbar{display:flex;flex-wrap:wrap;gap:10px 12px;align-items:center;background:rgba(15,24,43,.72);border:1px solid var(--line);border-radius:12px;padding:10px 12px;margin-bottom:14px;position:sticky;top:8px;z-index:20;backdrop-filter:blur(8px)}
.toolbar input[type=search],.toolbar select{background:#0a1222;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:7px 10px;font-family:inherit;font-size:13px;outline:none}
.toolbar input[type=search]{min-width:260px;flex:1 1 300px}
.toolbar input[type=search]:focus,.toolbar select:focus{border-color:rgba(56,189,248,.65);box-shadow:0 0 0 3px rgba(56,189,248,.12)}
.toolbar-info{margin-left:auto;color:var(--muted);font-size:12px;font-family:var(--mono);white-space:nowrap}
.layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(380px,470px);gap:14px;align-items:start}
.parts{display:flex;flex-direction:column;gap:14px;min-width:0}
.parts .panel{margin-bottom:0}
.part-head{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;padding:12px 16px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,rgba(20,33,56,.75),rgba(15,24,43,.5));flex-wrap:wrap}
.part-headline{display:flex;align-items:center;gap:9px;flex-wrap:wrap;min-width:0}
.part-headline h2{margin:0;font-size:15px;font-weight:700;letter-spacing:.01em}
.part-symbol{font-family:var(--mono);font-size:11.5px;color:var(--accent-2)}
.part-range{font-family:var(--mono);font-size:11.5px;color:var(--muted);text-align:right;line-height:1.6;white-space:nowrap}
.part-range b{color:#e2e8f0;font-weight:600}
.part-desc{margin:0;padding:10px 16px;color:var(--muted);font-size:12px;line-height:1.65;border-bottom:1px solid rgba(148,163,184,.07)}
.seg-head,.seg-row{display:grid;grid-template-columns:minmax(140px,180px) minmax(190px,1.1fr) minmax(160px,1fr) 92px;gap:10px;align-items:center;padding:8px 16px}
.seg-head{font-size:10.5px;color:var(--faint);text-transform:uppercase;letter-spacing:.05em;border-bottom:1px solid rgba(148,163,184,.08);background:rgba(10,18,34,.35)}
.seg-row{border-left:3px solid transparent;border-bottom:1px solid rgba(148,163,184,.055);cursor:pointer;transition:background .12s ease,border-color .12s ease;min-height:54px}
.seg-row:hover{background:rgba(56,189,248,.06)}
.seg-row.selected{border-left-color:var(--accent);background:rgba(56,189,248,.11);box-shadow:inset 0 0 0 1px rgba(125,211,252,.35)}
.seg-range{font-family:var(--mono);font-size:11.5px;color:#a5b7d1;line-height:1.55}
.seg-range b{color:#e2e8f0;font-weight:600}
.seg-range span{display:block;font-size:10.5px;color:var(--faint)}
.seg-owner{min-width:0}
.seg-main{font-family:var(--mono);font-size:12.5px;color:#f1f5f9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.seg-sub{display:flex;gap:8px;flex-wrap:wrap;margin-top:3px;font-size:10.5px;color:var(--faint);font-family:var(--mono)}
.seg-sub .addr{color:#a5b7d1}
.seg-sub .fn{color:var(--accent-2)}
.seg-desc{color:#cbd5e1;font-size:11.8px;line-height:1.5;min-width:0;word-break:break-word}
.seg-micro{text-align:right;font-family:var(--mono);font-size:11px;color:#cbd5e1;line-height:1.5}
.seg-micro span{display:block;font-size:10px;color:var(--faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.side{position:sticky;top:76px;display:flex;flex-direction:column;gap:14px;min-width:0;max-height:calc(100vh - 92px);overflow-y:auto;overscroll-behavior:contain;padding-right:4px;scrollbar-width:thin;scrollbar-color:rgba(148,163,184,.38) transparent}
.side::-webkit-scrollbar{width:8px}
.side::-webkit-scrollbar-thumb{background:rgba(148,163,184,.32);border-radius:99px}
.side::-webkit-scrollbar-track{background:transparent}
.side .panel{margin-bottom:0;flex:0 0 auto}
.detail{padding:14px}
.detail-empty{color:var(--muted);font-size:12.5px;line-height:1.75}
.detail-title{font-family:var(--mono);font-size:14.5px;font-weight:700;color:#f8fafc;word-break:break-word;line-height:1.5}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 12px}
.chip{font-family:var(--mono);font-size:11px;color:#cbd5e1;background:rgba(148,163,184,.11);border:1px solid rgba(148,163,184,.12);border-radius:999px;padding:2px 8px}
.chip.cyan{color:#a5f3fc;border-color:rgba(56,189,248,.28);background:rgba(56,189,248,.10)}
.dstats{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:12px}
.dstat{background:rgba(8,14,27,.55);border:1px solid var(--line);border-radius:9px;padding:8px 10px}
.dstat .k{font-size:10.5px;color:var(--muted)}
.dstat .v{font-family:var(--mono);font-size:13px;font-weight:700;margin-top:2px;color:#f8fafc;word-break:break-all}
.section-label{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--faint);margin:14px 0 6px;font-weight:700}
.desc-box{background:rgba(8,14,27,.55);border:1px solid var(--line);border-radius:9px;padding:9px 11px;font-size:12.5px;line-height:1.7;color:#e2e8f0}
.bfcode{display:block;background:#080f1d;border:1px solid var(--line);border-radius:9px;padding:10px 12px;font-family:var(--mono);font-size:12px;line-height:1.75;word-break:break-all;white-space:pre-wrap;color:#cbd5e1;max-height:180px;overflow:auto}
.bp{color:#4ade80}.bm{color:#f87171}.br{color:#60a5fa}.bl{color:#c084fc}.bb{color:#fbbf24}.bio{color:#f472b6}.bmore{color:var(--faint)}
.opchips{display:flex;flex-wrap:wrap;gap:5px}
.opchip{display:inline-flex;align-items:baseline;gap:4px;font-family:var(--mono);font-size:11px;background:rgba(148,163,184,.09);border:1px solid rgba(148,163,184,.13);border-radius:6px;padding:3px 7px;color:#cbd5e1;cursor:help}
.opchip b{color:#f8fafc;font-weight:600}
.opchip i{font-style:normal;color:var(--faint);font-size:10.5px}
.s1box{background:#080f1d;border:1px solid var(--line);border-radius:9px;padding:9px 11px;font-family:var(--mono);font-size:11.5px;line-height:1.65;color:#cbd5e1;white-space:pre-wrap;word-break:break-all;max-height:190px;overflow:auto}
.note{font-size:11px;color:var(--faint);line-height:1.6;margin-top:6px}
.func-scroll{max-height:300px;overflow:auto}
.func-table td:first-child{font-family:var(--mono);color:#7dd3fc}
.empty-filter{padding:28px;text-align:center;color:var(--muted)}
.foot{margin-top:18px;color:var(--faint);font-size:11px;text-align:center}
@media (max-width:1150px){
  .layout{grid-template-columns:1fr}
  .side{position:static;max-height:none;overflow:visible;padding-right:0}
  .guide-grid{grid-template-columns:1fr}
  .cards{grid-template-columns:repeat(2,1fr)}
}
@media (max-width:760px){
  .page{padding:16px 12px 32px}
  .seg-head,.seg-row{grid-template-columns:minmax(120px,150px) minmax(150px,1fr)}
  .seg-desc,.seg-micro,.seg-head div:nth-child(3),.seg-head div:nth-child(4){display:none}
  .toolbar-info{margin-left:0}
}
</style>
</head>
<body>
<div class="page">
  <header class="hero">
    <div>
      <div class="eyebrow">BF EXPLAIN</div>
      <h1>Brainfuck 编译解释</h1>
      <div class="meta" id="meta"></div>
    </div>
    <div class="cards" id="cards"></div>
  </header>

  <section class="panel guide">
    <div class="panel-head">
      <div><div class="panel-title">这份 BF 是什么</div>
      <div class="panel-sub">从 RV32I 到 stage1 再到 Brainfuck 的三级结构</div></div>
    </div>
    <div class="guide-grid">
      <div class="guide-col">
        <h3>编译链</h3>
        <p>这份 BF 是编译产物：每条 RV32I 汇编指令先被编译成 stage1 三磁带 32 位程序，
        再由 stage1 翻译器静态展开为 8 位 Brainfuck。stage1 的指针位置在编译期完全确定，
        因此每条微指令作用在哪个 BF cell 都是确定的。</p>
        <ul class="facts">
          <li>每个 32 位 stage1 单元 = <b>4 个 BF cell</b>（小端 4 字节）</li>
          <li>每个 stage1 单元槽 = <b>48 格</b>：3 条磁带各 4 字节 + 36 格私有暂存</li>
          <li>BF 用字节通道宏直接实现 32 位运算，运行时没有解释器分派</li>
        </ul>
      </div>
      <div class="guide-col">
        <h3>BF 字符统计</h3>
        <div id="bfCounts" class="counts"></div>
      </div>
      <div class="guide-col">
        <h3>阅读方式</h3>
        <p>下方按 BF 偏移顺序列出所有顶层分区，再细分为片段。点击任意片段，可在右侧查看
        它对应当前 RV32I 指令、stage1 微指令构成、源码节选与 BF 代码片段。</p>
        <div class="legend-kinds" id="kindLegend"></div>
        <h3>stage1 微指令 Top</h3>
        <div class="topops" id="topOps"></div>
      </div>
    </div>
  </section>

  <section class="panel overview">
    <div class="panel-head">
      <div><div class="panel-title">BF 文件结构总览</div>
      <div class="panel-sub">按 BF 偏移顺序排列的顶层分区；悬停查看，点击跳转</div></div>
      <div class="panel-sub" id="structInfo"></div>
    </div>
    <div class="struct-bar-wrap">
      <div class="struct-bar" id="structBar"></div>
      <div class="tip" id="barTip"></div>
    </div>
    <div class="part-table-scroll">
      <table class="part-table">
        <thead><tr><th>#</th><th>分区</th><th>类型</th><th class="num">BF 区间</th>
        <th class="num">长度</th><th class="num">占比</th><th class="num">汇编指令</th><th>功能</th></tr></thead>
        <tbody id="partBody"></tbody>
      </table>
    </div>
  </section>

  <div class="toolbar">
    <input id="search" type="search" placeholder="搜索汇编指令 / 地址 / 函数 / 标签 / BF 区间…">
    <select id="kindFilter">
      <option value="">全部类型</option>
      <option value="insn">汇编指令</option>
      <option value="guard">基本块守卫</option>
      <option value="init">初始化</option>
      <option value="dispatch">外层分派</option>
      <option value="mem_load">动态读服务</option>
      <option value="mem_store">动态写服务</option>
      <option value="linux_service">系统调用</option>
    </select>
    <span id="filterInfo" class="toolbar-info"></span>
  </div>

  <div class="layout">
    <section class="parts" id="parts"></section>
    <aside class="side">
      <section class="panel">
        <div class="panel-head">
          <div><div class="panel-title">片段详情</div>
          <div class="panel-sub" id="detailSub">点击左侧任意片段查看详细解释</div></div>
        </div>
        <div class="detail" id="detail"></div>
      </section>
      <section class="panel">
        <div class="panel-head">
          <div><div class="panel-title">函数分布</div>
          <div class="panel-sub">按 BF 生成顺序汇总</div></div>
          <div class="panel-sub" id="funcCount"></div>
        </div>
        <div class="func-scroll">
          <table class="func-table">
            <thead><tr><th>函数</th><th class="num">指令</th>
            <th class="num">BF 字符</th><th class="num">占比</th></tr></thead>
            <tbody id="funcBody"></tbody>
          </table>
        </div>
      </section>
    </aside>
  </div>

  <div class="foot">由 bfvmn 编译链的确定性映射生成：BF 区间 ↔ 汇编指令 ↔ stage1 微指令；报告自包含，可离线打开。</div>
</div>

<script id="explain-data" type="application/json">__DATA_JSON__</script>
<script>
(function(){
  'use strict';
  const D = JSON.parse(document.getElementById('explain-data').textContent);
  const segs = D.segments || [];
  const parts = D.parts || [];
  const byId = new Map(segs.map(s => [s.id, s]));
  const partById = new Map(parts.map(p => [p.id, p]));
  const N = D.bf_commands || 0;
  const totalBf = N || 1;
  const BF_ORDER = ['+','-','>','<','[',']','.',','];
  const BF_MEANING = {
    '+': '当前 cell 加 1', '-': '当前 cell 减 1',
    '>': '数据指针右移一格', '<': '数据指针左移一格',
    '[': '当前 cell 为 0 时跳过匹配的 ]', ']': '当前 cell 非 0 时跳回匹配的 [',
    '.': '输出当前 cell 低 8 位为字节', ',': '读入一个字节到当前 cell'
  };
  const BF_SHORT = {
    '+': '加 1', '-': '减 1', '>': '指针右移', '<': '指针左移',
    '[': '循环开始（为 0 跳过）', ']': '循环回边（非 0 回跳）',
    '.': '输出字节', ',': '读入字节'
  };
  const BF_COLOR = {'+':'#4ade80','-':'#f87171','>':'#60a5fa','<':'#c084fc','[':'#fbbf24',']':'#fbbf24','.':'#f472b6',',':'#f472b6'};
  const PART_KIND = {
    init: {label:'初始化', color:'#34d399'},
    dispatch_head: {label:'分派入口', color:'#38bdf8'},
    dispatch_tail: {label:'分派回边', color:'#60a5fa'},
    block: {label:'基本块', color:'#a78bfa'},
    mem_load: {label:'动态读服务', color:'#fb7185'},
    mem_store: {label:'动态写服务', color:'#f97316'},
    linux_service: {label:'系统调用', color:'#eab308'},
    code: {label:'汇编代码', color:'#94a3b8'},
    other: {label:'其他', color:'#94a3b8'}
  };
  const SEG_KIND = {
    insn: {label:'汇编指令', color:'#38bdf8'},
    guard: {label:'基本块守卫', color:'#a78bfa'},
    init: {label:'初始化', color:'#34d399'},
    dispatch: {label:'外层分派', color:'#60a5fa'},
    mem_load: {label:'动态读服务', color:'#fb7185'},
    mem_store: {label:'动态写服务', color:'#f97316'},
    linux_service: {label:'系统调用', color:'#eab308'},
    other: {label:'其他', color:'#94a3b8'}
  };
  function esc(s){
    return String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({
      '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
    })[ch]);
  }
  function fmt(n){
    n = Number(n || 0);
    return n.toLocaleString('en-US');
  }
  function fmtCompact(n){
    n = Number(n || 0);
    if (n >= 1e12) return (n / 1e12).toFixed(2) + 'T';
    if (n >= 1e9) return (n / 1e9).toFixed(2) + 'G';
    if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
    return String(n);
  }
  function pctOf(n){ return totalBf > 0 ? (n / totalBf * 100) : 0; }
  function kindBadge(kind, map){
    const m = map[kind] || {label:kind, color:'#94a3b8'};
    return '<span class="kind" style="color:' + m.color + ';border-color:' + m.color + '55;background:' + m.color + '14">' +
      esc(m.label) + '</span>';
  }
  function partColor(p){ return (PART_KIND[p.kind] || PART_KIND.other).color; }

  // ---- Header info ----
  const st = D.stats || {};
  document.getElementById('meta').innerHTML =
    '<span>源文件 <code>' + esc(D.source) + '</code></span>' +
    '<span>入口 <code>' + esc(D.entry || '—') + '</code></span>' +
    '<span>程序 <code>' + esc(D.program) + '</code></span>' +
    '<span>架构 <code>' + esc(D.arch || 'rv32i') + '</code></span>' +
    '<span>RAM <code>' + fmt(D.ram_bytes) + ' B</code></span>' +
    (D.linux_syscalls ? '<span>Linux 系统调用已启用</span>' : '');
  const formatSub = D.format === 'bfc'
    ? ('.bfc ' + fmt(D.compressed_size) + ' 字节（LZMA）')
    : '未压缩 .bf 文本';
  const cards = [
    ['BF 指令数', fmt(N), formatSub],
    ['顶层分区', fmt(parts.length), fmt(st.segments) + ' 个细分片段'],
    ['汇编指令', fmt(st.asm_insns), '镜像共 ' + fmt(st.image_insns) + ' 条 · ' +
      fmt(st.insn_segments) + ' 个指令片段'],
    ['stage1 微指令', fmtCompact(st.stage1_ops), 'stage1 源码 ' + fmt(D.s1_lines) + ' 行']
  ];
  document.getElementById('cards').innerHTML = cards.map(c =>
    '<div class="card"><div class="k">' + esc(c[0]) + '</div><div class="v">' + esc(c[1]) +
    '</div><div class="s" title="' + esc(c[2]) + '">' + esc(c[2]) + '</div></div>').join('');

  // ---- Character counts ----
  const counts = D.bf_counts || {};
  let maxCount = 1;
  BF_ORDER.forEach(ch => { if ((counts[ch] || 0) > maxCount) maxCount = counts[ch]; });
  document.getElementById('bfCounts').innerHTML = BF_ORDER.map(ch => {
    const c = counts[ch] || 0;
    const w = c > 0 ? Math.max(2, Math.log1p(c) / Math.log1p(maxCount) * 100) : 0;
    return '<div class="cnt" title="' + esc(BF_MEANING[ch] || '') + '">' +
      '<span class="ch" style="color:' + BF_COLOR[ch] + '">' + esc(ch) + '</span>' +
      '<span class="lbl">' + esc(BF_SHORT[ch] || BF_MEANING[ch] || '') + '</span>' +
      '<span class="bar"><i style="width:' + w.toFixed(1) + '%;background:' + BF_COLOR[ch] + '"></i></span>' +
      '<span class="num">' + fmtCompact(c) + '</span></div>';
  }).join('');

  // ---- Legend and top micro-ops ----
  const seenKinds = [];
  parts.forEach(p => { if (!seenKinds.includes(p.kind)) seenKinds.push(p.kind); });
  document.getElementById('kindLegend').innerHTML = seenKinds.map(k => {
    const m = PART_KIND[k] || PART_KIND.other;
    return '<span><i style="background:' + m.color + '"></i>' + esc(m.label) + '</span>';
  }).join('');

  function opTitle(key){
    const base = key.charAt(0);
    const last = key.charAt(key.length - 1);
    const form = (last === '#' || last === '@') ? last : '';
    const tape = form ? key.slice(1, -1) : key.slice(1);
    const help = (D.op_help || {})[base] || 'stage1 操作';
    const formTxt = form === '#' ? ' · 立即数形态' : (form === '@' ? ' · 绝对下标形态' : ' · 邻接形态');
    return '磁带 ' + tape + ' · ' + help + formTxt;
  }
  function opChip(key, count, small){
    return '<span class="opchip" title="' + esc(opTitle(key)) + '"><b>' + esc(key) +
      '</b><i>× ' + fmt(count) + '</i></span>';
  }
  document.getElementById('topOps').innerHTML = (D.stage1_top || []).map(it =>
    opChip(it[0], it[1], true)).join('') || '<span class="note">无</span>';

  // ---- Structure bar and part table ----
  const structInfo = document.getElementById('structInfo');
  structInfo.textContent = parts.length + ' 个分区 · ' + fmt(N) + ' 个 BF 字符';
  const barEl = document.getElementById('structBar');
  const barTip = document.getElementById('barTip');
  barEl.innerHTML = parts.map(p => {
    const w = p.chars / totalBf * 100;
    return '<div class="bar-seg" data-pid="' + p.id + '" style="flex:' + p.chars + ' 1 0;background:' +
      partColor(p) + '" title="' + esc(p.label + ' · ' + fmt(p.chars) + ' 字符') + '"></div>';
  }).join('');
  function showBarTip(evt, p){
    if (!p){ barTip.style.display = 'none'; return; }
    barTip.innerHTML =
      '<b>' + esc(p.label) + '</b><br>' +
      '类型：' + esc((PART_KIND[p.kind] || PART_KIND.other).label) + '<br>' +
      'BF #' + fmt(p.start) + ' – #' + fmt(p.end - 1) + ' · ' + fmt(p.chars) + ' 字符（' + p.pct.toFixed(2) + '%）<br>' +
      '片段 ' + p.seg_ids.length + ' 个' + (p.addr_hex ? ' · 地址 ' + esc(p.addr_hex) : '');
    barTip.style.display = 'block';
    const wrapRect = barEl.parentElement.getBoundingClientRect();
    let left = evt.clientX - wrapRect.left + 14;
    let top = evt.clientY - wrapRect.top - 10;
    const tw = barTip.offsetWidth, th = barTip.offsetHeight;
    if (left + tw > wrapRect.width - 8) left = evt.clientX - wrapRect.left - tw - 12;
    if (top + th > wrapRect.height - 4) top = wrapRect.height - th - 4;
    barTip.style.left = Math.max(6, left) + 'px';
    barTip.style.top = Math.max(6, top) + 'px';
  }
  barEl.addEventListener('mousemove', evt => {
    const el = evt.target.closest('.bar-seg');
    showBarTip(evt, el ? partById.get(Number(el.getAttribute('data-pid'))) : null);
  });
  barEl.addEventListener('mouseleave', () => { barTip.style.display = 'none'; });
  barEl.addEventListener('click', evt => {
    const el = evt.target.closest('.bar-seg');
    if (!el) return;
    gotoPart(Number(el.getAttribute('data-pid')));
  });

  document.getElementById('partBody').innerHTML = parts.map(p => {
    return '<tr data-pid="' + p.id + '">' +
      '<td class="num">' + p.id + '</td>' +
      '<td><div class="p-label"><b>' + esc(p.label) + '</b>' +
        '<span>' + esc([p.symbol, p.addr_hex].filter(Boolean).join(' · ') || '编译器生成') + '</span></div></td>' +
      '<td>' + kindBadge(p.kind, PART_KIND) + '</td>' +
      '<td class="num">#' + fmt(p.start) + '–#' + fmt(p.end - 1) + '</td>' +
      '<td class="num">' + fmt(p.chars) + '</td>' +
      '<td class="num">' + p.pct.toFixed(2) + '%</td>' +
      '<td class="num">' + (p.kind === 'block' ? p.n_insn : '—') + '</td>' +
      '<td><div class="p-desc">' + esc(p.desc) + '</div></td></tr>';
  }).join('');
  document.getElementById('partBody').addEventListener('click', evt => {
    const tr = evt.target.closest('tr[data-pid]');
    if (tr) gotoPart(Number(tr.getAttribute('data-pid')));
  });

  function gotoPart(pid){
    const el = document.getElementById('part-' + pid);
    if (el) el.scrollIntoView({block:'start', behavior:'smooth'});
    const p = partById.get(pid);
    if (p && p.seg_ids.length){
      state.selected = p.seg_ids[0];
      highlightSelection();
      renderDetail(byId.get(state.selected));
    }
  }

  // ---- Function table ----
  const funcs = D.functions || [];
  document.getElementById('funcCount').textContent = funcs.length + ' 个函数';
  document.getElementById('funcBody').innerHTML = funcs.length ? funcs.map((f, i) =>
    '<tr data-fn="' + i + '"><td>' + esc(f.name) + '</td><td class="num">' + fmt(f.insns) +
    '</td><td class="num">' + fmtCompact(f.chars) + '</td><td class="num">' + f.pct.toFixed(2) + '%</td></tr>'
  ).join('') : '<tr><td colspan="4" style="color:var(--muted)">无汇编指令</td></tr>';
  document.getElementById('funcBody').addEventListener('click', evt => {
    const tr = evt.target.closest('tr[data-fn]');
    if (!tr) return;
    const f = funcs[Number(tr.getAttribute('data-fn'))];
    if (f) gotoPart(f.first_part);
  });

  // ---- Left-side parts and segments ----
  const state = {query:'', kind:'', selected:null};
  const partsEl = document.getElementById('parts');
  const filterInfo = document.getElementById('filterInfo');

  function segMatches(seg, q, kind){
    if (kind && seg.kind !== kind) return false;
    if (!q) return true;
    const p = partById.get(seg.part_id);
    const hay = [
      seg.asm, seg.label, seg.addr_hex, seg.symbol, seg.owner, seg.desc,
      seg.insn_desc, '#' + seg.start, '#' + (seg.end - 1), seg.start, seg.end,
      p ? (p.label + ' ' + p.desc + ' ' + (p.symbol || '')) : ''
    ].join(' ').toLowerCase();
    return hay.includes(q);
  }
  function segRowHtml(seg){
    const pct = pctOf(seg.chars);
    const main = seg.kind === 'insn' ? seg.asm : seg.label;
    const subs = [];
    if (seg.addr_hex) subs.push('<span class="addr">' + esc(seg.addr_hex) + '</span>');
    if (seg.symbol) subs.push('<span class="fn">' + esc(seg.symbol) + '</span>');
    if (seg.line) subs.push('<span>.s L' + esc(seg.line) + '</span>');
    if (!subs.length) subs.push('<span>编译器生成</span>');
    const top = (seg.s1 && seg.s1.ops && seg.s1.ops.length) ? seg.s1.ops[0] : null;
    return '<div class="seg-row" data-sid="' + seg.id + '">' +
      '<div class="seg-range"><b>#' + fmt(seg.start) + '–#' + fmt(seg.end - 1) + '</b>' +
        '<span>' + fmt(seg.chars) + ' 字符 · ' + pct.toFixed(2) + '%</span></div>' +
      '<div class="seg-owner"><div class="seg-main" title="' + esc(main) + '">' + esc(main) + '</div>' +
        '<div class="seg-sub">' + subs.join('') + '</div></div>' +
      '<div class="seg-desc">' + esc(seg.desc) + '</div>' +
      '<div class="seg-micro">' + fmt(seg.s1 ? seg.s1.n_ops : 0) + ' 条' +
        (top ? '<span>' + esc(top[0]) + ' × ' + fmt(top[1]) + '</span>' : '') + '</div>' +
    '</div>';
  }
  function renderParts(){
    const q = state.query.trim().toLowerCase();
    let shown = 0;
    const out = [];
    for (const p of parts){
      const rows = [];
      for (const sid of p.seg_ids){
        const seg = byId.get(sid);
        if (!seg || !segMatches(seg, q, state.kind)) continue;
        rows.push(segRowHtml(seg));
        shown++;
      }
      if (!rows.length) continue;
      out.push(
        '<section class="panel part" id="part-' + p.id + '">' +
          '<div class="part-head"><div class="part-headline">' +
            kindBadge(p.kind, PART_KIND) +
            '<h2>' + esc(p.label) + '</h2>' +
            (p.symbol ? '<span class="part-symbol">' + esc(p.symbol) + '</span>' : '') +
            (p.addr_hex ? '<span class="part-symbol">' + esc(p.addr_hex) + '</span>' : '') +
          '</div><div class="part-range">' +
            '<b>BF #' + fmt(p.start) + ' – #' + fmt(p.end - 1) + '</b><br>' +
            fmt(p.chars) + ' 字符 · ' + p.pct.toFixed(2) + '% · ' +
            p.seg_ids.length + ' 片段</div></div>' +
          '<p class="part-desc">' + esc(p.desc) + '</p>' +
          '<div class="seg-head"><div>BF 区间 / 长度</div><div>归属 / 对应汇编指令</div>' +
            '<div>功能说明</div><div style="text-align:right">stage1 微指令</div></div>' +
          rows.join('') +
        '</section>');
    }
    partsEl.innerHTML = out.join('') || '<div class="panel empty-filter">没有匹配的片段，请调整搜索或类型筛选。</div>';
    filterInfo.textContent = '显示 ' + fmt(shown) + ' / ' + fmt(segs.length) + ' 个片段';
    highlightSelection();
  }

  // ---- Details ----
  function colorBf(s){
    let out = '';
    for (const ch of s){
      const col = BF_COLOR[ch];
      out += col ? '<span style="color:' + col + '">' + esc(ch) + '</span>' : esc(ch);
    }
    return out;
  }
  function renderDetail(seg){
    const el = document.getElementById('detail');
    if (!seg){
      document.getElementById('detailSub').textContent = '点击左侧任意片段查看详细解释';
      el.innerHTML = '<div class="detail-empty">左侧每一行是 BF 文件的一个连续片段。点击它，' +
        '这里会显示：该片段的 BF 区间与代码预览、对应的 RV32I 汇编指令及语义、' +
        'stage1 微指令构成与源码节选、以及它所在分区的上下文。</div>';
      return;
    }
    const p = partById.get(seg.part_id);
    const pct = pctOf(seg.chars);
    const chips = [
      kindBadge(seg.kind, SEG_KIND),
      seg.addr_hex ? '<span class="chip cyan">' + esc(seg.addr_hex) + '</span>' : '',
      seg.line ? '<span class="chip">.s 第 ' + esc(seg.line) + ' 行</span>' : '',
      seg.symbol ? '<span class="chip">' + esc(seg.symbol) + '</span>' : '',
      '<span class="chip">' + esc(p ? p.label : '') + '</span>'
    ].join('');
    const s1 = seg.s1 || {ops:[], preview:[], n_ops:0, line_lo:0, line_hi:0, n_lines:0, more:false};
    const opHtml = (s1.ops || []).map(it => opChip(it[0], it[1])).join('') ||
      '<span class="note">该片段未记录 stage1 微指令明细</span>';
    const s1Preview = (s1.preview || []).map(line =>
      line === '…' ? '<span style="color:var(--faint)">     …</span>' : esc(line)).join('\n');
    const head = seg.bf_preview || '';
    const prevHtml = '<code class="bfcode">' + colorBf(head) +
      (seg.bf_truncated ? '<span class="bfmore"> …</span>' : '') + '</code>';
    const prevNote = seg.bf_truncated
      ? '仅展示片段开头的 ' + fmt(head.length) + ' 个 BF 字符；该片段共 ' + fmt(seg.chars) + ' 个字符。'
      : '这是该片段的完整 BF 代码（共 ' + fmt(seg.chars) + ' 个字符）。';
    const sem = seg.kind === 'insn'
      ? (seg.insn_desc || '（暂无该指令的中文语义描述，请参考汇编文本）')
      : (p ? p.desc : seg.desc);
    const s1Meta = 'stage1 第 ' + fmt(s1.line_lo) + '–' + fmt(s1.line_hi) + ' 行，共 ' +
      fmt(s1.n_ops) + ' 条微指令（节选展示）';

    el.innerHTML =
      '<div class="detail-title">' + esc(seg.kind === 'insn' ? seg.asm : seg.label) + '</div>' +
      '<div class="chips">' + chips + '</div>' +
      '<div class="dstats">' +
        '<div class="dstat"><div class="k">BF 区间（含首尾）</div><div class="v">#' + fmt(seg.start) + ' – #' + fmt(seg.end - 1) + '</div></div>' +
        '<div class="dstat"><div class="k">BF 字符数 / 占比</div><div class="v">' + fmt(seg.chars) + ' · ' + pct.toFixed(2) + '%</div></div>' +
        '<div class="dstat"><div class="k">stage1 微指令</div><div class="v">' + fmt(s1.n_ops) + ' 条</div></div>' +
        '<div class="dstat"><div class="k">对应 RV32I 地址</div><div class="v">' + esc(seg.addr_hex || '—') + '</div></div>' +
      '</div>' +

      '<div class="section-label">汇编指令功能</div>' +
      '<div class="desc-box">' + esc(sem) + '</div>' +
      (seg.kind === 'insn' && seg.symbol ? '<div class="note">位于函数 <b>' + esc(seg.symbol) +
        '</b>，汇编源文件第 ' + esc(seg.line) + ' 行。</div>' : '') +

      '<div class="section-label">BF 代码片段</div>' +
      prevHtml +
      '<div class="note">' + prevNote + '</div>' +

      '<div class="section-label">stage1 微指令构成</div>' +
      '<div class="opchips">' + opHtml + '</div>' +
      '<div class="note">' + esc(s1Meta) + '</div>' +

      '<div class="section-label">stage1 源码节选</div>' +
      '<div class="s1box">' + (s1Preview || '（无）') + '</div>' +
      (s1.more ? '<div class="note">中间省略了部分 stage1 行；完整源码见编译中间文件 prog.s1。</div>' : '') +

      (p ? '<div class="section-label">所在分区</div>' +
        '<div class="desc-box"><b>' + esc(p.label) + '</b><br>' + esc(p.desc) + '</div>' : '') +

      '<div class="note">单元布局：每个 stage1 32 位单元占 4 个连续 BF cell（小端 4 字节）；' +
      '每个单元槽 48 格 = 3 条磁带各 4 字节 + 36 格私有暂存。BF 字符直接操作这些 cell，' +
      '实现 32 位加减、逻辑、移位、比较与内存读写。</div>';
  }
  function highlightSelection(){
    partsEl.querySelectorAll('.seg-row.selected').forEach(el => el.classList.remove('selected'));
    if (state.selected != null){
      const el = partsEl.querySelector('.seg-row[data-sid="' + state.selected + '"]');
      if (el) el.classList.add('selected');
    }
    barEl.querySelectorAll('.bar-seg.selected').forEach(el => el.classList.remove('selected'));
    if (state.selected != null){
      const seg = byId.get(state.selected);
      if (seg){
        const bar = barEl.querySelector('.bar-seg[data-pid="' + seg.part_id + '"]');
        if (bar) bar.classList.add('selected');
      }
    }
  }
  function selectSegment(sid){
    state.selected = sid;
    highlightSelection();
    const seg = byId.get(sid);
    renderDetail(seg || null);
    if (seg){
      const p = partById.get(seg.part_id);
      document.getElementById('detailSub').textContent =
        (p ? p.label : '') + ' · 片段 #' + seg.id;
    }
    const sideEl = document.querySelector('.side');
    if (sideEl) sideEl.scrollTop = 0;
  }
  partsEl.addEventListener('click', evt => {
    const row = evt.target.closest('.seg-row[data-sid]');
    if (!row) return;
    selectSegment(Number(row.getAttribute('data-sid')));
  });

  // ---- Search and filter ----
  const searchEl = document.getElementById('search');
  searchEl.addEventListener('input', () => {
    state.query = searchEl.value;
    renderParts();
  });
  document.getElementById('kindFilter').addEventListener('change', evt => {
    state.kind = evt.target.value;
    renderParts();
  });

  // ---- Initialization ----
  renderParts();
  renderDetail(null);
})();
</script>
</body>
</html>
"""
