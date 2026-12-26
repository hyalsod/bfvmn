#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ASM-instruction-level code heatmap and HTML report.

Uses pipeline determinism (same input -> same stage1/BF) to merge
rv32i_to_s1 line ownership with s1_to_bf BF byte ranges, mapping each BF
range [start, end) to an assembly instruction (RV32I address / .s line).
bfr --heatmap-region-map/--heatmap-region-data aggregates per-character
counts per range; write_report emits a self-contained report.html.
"""

from __future__ import annotations

import bisect
import html
import json
import math
import re
import shutil
from pathlib import Path

_INSN_RE = re.compile(r"^insn:0x([0-9a-fA-F]+)$")
_GUARD_RE = re.compile(r"^guard:0x([0-9a-fA-F]+)$")


def _function_table(symbols: dict, sections: dict | None) -> tuple[list[int], list[str]]:
    exec_sections = set()
    if sections:
        for name, sec in sections.items():
            if "x" in str(sec.get("flags") or ""):
                exec_sections.add(name)
    funcs = []
    for name, ent in (symbols or {}).items():
        addr = ent.get("addr")
        if not isinstance(addr, int):
            continue
        sec = ent.get("section", "")
        is_func = ent.get("type") == "func"
        if is_func or (sec in exec_sections and not name.startswith((".L", "$"))):
            funcs.append((addr, name))
    funcs.sort(key=lambda x: (x[0], x[1]))
    addrs = [a for a, _ in funcs]
    names = [n for _, n in funcs]
    return addrs, names


def _func_for(addr: int, table: tuple[list[int], list[str]]) -> str:
    addrs, names = table
    i = bisect.bisect_right(addrs, addr) - 1
    return names[i] if i >= 0 else ""


def _insn_lookup_table(instructions: list[dict]) -> list[int]:
    return [int(it["addr"]) for it in instructions]


def _find_insn(addr: int, instructions: list[dict], starts: list[int]) -> int | None:
    i = bisect.bisect_right(starts, addr) - 1
    if i >= 0:
        it = instructions[i]
        if int(it["addr"]) <= addr < int(it["addr"]) + max(4, int(it.get("size", 4))):
            return i
    return None


def build_mapping(segments, total_bf: int, instructions: list[dict],
                  symbols: dict, sections: dict | None = None):
    """Map BF segment owners to regions.

    Returns ``(map_entries, regions, rows)``:
      map_entries: [(start, end, region_id)] in BF order, covering [0, total_bf)
      regions   : per-region metadata (without exec)
      rows      : assembly rows matching instructions (region_id may be None)
    """
    instructions = sorted(instructions or [], key=lambda x: (int(x["addr"]), int(x.get("line", 0))))
    starts = _insn_lookup_table(instructions)
    funcs = _function_table(symbols or {}, sections)

    expected = 0
    for s, e, _owner in segments:
        if e <= s:
            continue
        if s != expected:
            raise ValueError(
                f"BF 片段覆盖不连续：期望从 {expected} 开始，实际 {s}（区间 {s}..{e}）")
        expected = e
    if expected != total_bf:
        raise ValueError(
            f"BF 片段总长 {expected} 与程序 BF 指令数 {total_bf} 不一致")

    regions: list[dict] = []
    region_by_key: dict[tuple, int] = {}
    map_entries: list[tuple[int, int, int]] = []

    for s, e, owner in segments:
        if e <= s:
            continue
        m = _INSN_RE.match(owner)
        if m:
            addr = int(m.group(1), 16)
            idx = _find_insn(addr, instructions, starts)
            key = ("insn", idx) if idx is not None else ("raw", addr)
        elif _GUARD_RE.match(owner):
            key = ("syn", owner)
        else:
            key = ("syn", owner)

        rid = region_by_key.get(key)
        if rid is None:
            rid = len(regions)
            region_by_key[key] = rid
            if key[0] == "insn":
                it = instructions[key[1]]
                iaddr = int(it["addr"])
                reg = {
                    "id": rid,
                    "kind": "insn",
                    "label": it.get("text", ""),
                    "addr": iaddr,
                    "asm": it.get("text", ""),
                    "line": int(it.get("line", 0)),
                    "symbol": _func_for(iaddr, funcs),
                    "asm_index": key[1],
                    "ranges": [],
                    "chars": 0,
                }
            elif key[0] == "raw":
                addr = key[1]
                reg = {
                    "id": rid,
                    "kind": "other",
                    "label": f"未列出的代码地址 0x{addr:08x}",
                    "addr": addr,
                    "asm": "",
                    "line": None,
                    "symbol": _func_for(addr, funcs),
                    "asm_index": None,
                    "ranges": [],
                    "chars": 0,
                }
            else:
                syn = key[1]
                if syn == "init":
                    reg = {"id": rid, "kind": "init", "label": "初始化与内存装载",
                           "addr": None, "line": None, "symbol": "", "asm_index": None,
                           "ranges": [], "chars": 0}
                elif syn == "dispatch":
                    reg = {"id": rid, "kind": "dispatch", "label": "外层分派循环",
                           "addr": None, "line": None, "symbol": "", "asm_index": None,
                           "ranges": [], "chars": 0}
                elif syn == "mem:load":
                    reg = {"id": rid, "kind": "mem_load", "label": "动态读服务（共享）",
                           "addr": None, "line": None, "symbol": "", "asm_index": None,
                           "ranges": [], "chars": 0}
                elif syn == "mem:store":
                    reg = {"id": rid, "kind": "mem_store", "label": "动态写服务（共享）",
                           "addr": None, "line": None, "symbol": "", "asm_index": None,
                           "ranges": [], "chars": 0}
                elif syn == "linux:service":
                    reg = {"id": rid, "kind": "linux_service", "label": "Linux 系统调用服务引擎",
                           "addr": None, "line": None, "symbol": "", "asm_index": None,
                           "ranges": [], "chars": 0}
                else:
                    gm = _GUARD_RE.match(syn)
                    if gm:
                        gaddr = int(gm.group(1), 16)
                        sym = _func_for(gaddr, funcs)
                        reg = {
                            "id": rid,
                            "kind": "guard",
                            "label": f"基本块守卫 0x{gaddr:08x}",
                            "addr": gaddr,
                            "line": None,
                            "symbol": sym,
                            "asm_index": None,
                            "ranges": [],
                            "chars": 0,
                        }
                    else:
                        reg = {"id": rid, "kind": "other", "label": syn,
                               "addr": None, "line": None, "symbol": "",
                               "asm_index": None, "ranges": [], "chars": 0}
            regions.append(reg)
        reg = regions[rid]
        if reg["ranges"] and reg["ranges"][-1][1] == s:
            reg["ranges"][-1][1] = e
        else:
            reg["ranges"].append([s, e])
        reg["chars"] += e - s
        if map_entries and map_entries[-1][1] == s and map_entries[-1][2] == rid:
            map_entries[-1] = (map_entries[-1][0], e, rid)
        else:
            map_entries.append((s, e, rid))

    rows = []
    for i, it in enumerate(instructions):
        rid = region_by_key.get(("insn", i))
        reg = regions[rid] if rid is not None else None
        iaddr = int(it["addr"])
        rows.append({
            "index": i,
            "addr": iaddr,
            "addr_hex": f"0x{iaddr:08x}",
            "size": int(it.get("size", 4)),
            "line": int(it.get("line", 0)),
            "asm": it.get("text", ""),
            "section": it.get("section", ""),
            "symbol": _func_for(iaddr, funcs),
            "region_id": rid,
            "chars": reg["chars"] if reg else 0,
            "ranges": [list(r) for r in reg["ranges"]] if reg else [],
        })
    return map_entries, regions, rows


def write_region_map(path: Path, map_entries) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write("#start\tend\tregion\n")
        for s, e, rid in map_entries:
            f.write(f"{s}\t{e}\t{rid}\n")


def read_region_counts(path: Path) -> tuple[dict[int, int], int | None]:
    counts: dict[int, int] = {}
    total = None
    with open(path, "r", encoding="ascii", errors="replace") as f:
        for line in f:
            line = line.rstrip("\r\n")
            if not line or line.startswith("#region"):
                continue
            if line.startswith("#total\t"):
                total = int(line.split("\t", 1)[1])
                continue
            if line.startswith("#"):
                continue
            a, b = line.split("\t")
            counts[int(a)] = int(b)
    return counts, total


def build_model(source: Path, program: Path, entry: str | None, bf_commands: int,
                stats: dict, rows: list[dict], regions: list[dict],
                counts: dict[int, int]) -> dict:
    """Attach execution counts and build the JSON-serializable report model."""
    for reg in regions:
        reg["exec"] = int(counts.get(reg["id"], 0))
        reg["avg"] = (reg["exec"] / reg["chars"]) if reg["chars"] else 0.0
    for row in rows:
        rid = row.get("region_id")
        reg = regions[rid] if rid is not None else None
        row["exec"] = int(reg["exec"]) if reg else 0
        row["avg"] = float(reg["avg"]) if reg else 0.0

    total_steps = int(stats.get("steps", sum(r["exec"] for r in regions)))
    asm_rows = []
    for row in rows:
        asm_rows.append({
            "index": row["index"],
            "addr": row["addr"],
            "addr_hex": row["addr_hex"],
            "size": row["size"],
            "line": row["line"],
            "asm": row["asm"],
            "symbol": row["symbol"],
            "section": row["section"],
            "region_id": row["region_id"],
            "exec": row["exec"],
            "chars": row["chars"],
            "avg": row["avg"],
            "ranges": row["ranges"],
        })
    misc = []
    for reg in regions:
        if reg["kind"] == "insn":
            continue
        misc.append({
            "id": reg["id"],
            "kind": reg["kind"],
            "label": reg["label"],
            "addr_hex": (f"0x{reg['addr']:08x}" if reg.get("addr") is not None else None),
            "line": reg.get("line"),
            "symbol": reg.get("symbol", ""),
            "exec": reg["exec"],
            "chars": reg["chars"],
            "avg": reg["avg"],
            "ranges": reg["ranges"],
        })
    misc.sort(key=lambda x: (-x["exec"], x["id"]))
    grid_w = max(1, math.ceil(math.sqrt(max(1, bf_commands))))
    grid_h = max(1, math.ceil(bf_commands / grid_w)) if bf_commands else 1
    return {
        "source": str(source),
        "program": str(program),
        "entry": entry or "",
        "bf_commands": int(bf_commands),
        "grid_w": grid_w,
        "grid_h": grid_h,
        "stats": {
            "steps": total_steps,
            "dispatched_ops": int(stats.get("dispatched_ops", 0)),
            "program_ops": int(stats.get("program_ops", 0)),
            "run_seconds": float(stats.get("run_seconds", 0.0)),
            "parse_seconds": float(stats.get("parse_seconds", 0.0)),
            "load_seconds": float(stats.get("load_seconds", 0.0)),
            "wall_seconds": float(stats.get("wall_seconds", 0.0)),
        },
        "rows": asm_rows,
        "misc": misc,
    }


def _json_for_script(obj) -> str:
    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return s.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def write_report(out_dir: Path, model: dict, asm_path: Path | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    if asm_path is not None and Path(asm_path).exists():
        shutil.copyfile(asm_path, out_dir / "program.s")
    (out_dir / "asm_heatmap.json").write_text(
        json.dumps(model, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    title = f"{Path(model['source']).name} · 汇编代码热力图"
    page = (_HTML_TEMPLATE
            .replace("__TITLE__", html.escape(title))
            .replace("__DATA_JSON__", _json_for_script(model)))
    report = out_dir / "report.html"
    report.write_text(page, encoding="utf-8")
    return report


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{
  --bg:#080e1b; --panel:#0f182b; --panel-2:#142138; --line:rgba(148,163,184,.16);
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
.page{max-width:1560px;margin:0 auto;padding:26px 26px 48px}
.hero{display:flex;gap:24px;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;margin-bottom:20px}
.eyebrow{font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:var(--accent-2);font-weight:700}
h1{font-size:26px;margin:6px 0 8px;font-weight:700;letter-spacing:.2px}
.meta{color:var(--muted);display:flex;flex-wrap:wrap;gap:8px 16px;font-size:12.5px}
.meta code{font-family:var(--mono);color:#cbd5e1;background:rgba(148,163,184,.10);padding:1px 6px;border-radius:5px}
.cards{display:grid;grid-template-columns:repeat(4,minmax(136px,1fr));gap:10px;min-width:min(640px,100%)}
.card{background:linear-gradient(180deg,rgba(20,33,56,.92),rgba(15,24,43,.92));border:1px solid var(--line);border-radius:12px;padding:12px 14px;box-shadow:0 10px 30px rgba(0,0,0,.18)}
.card .k{font-size:11px;color:var(--muted);letter-spacing:.04em}
.card .v{font-family:var(--mono);font-size:18px;font-weight:700;margin-top:4px;color:#f8fafc;word-break:break-all}
.card .s{font-size:11px;color:var(--faint);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.toolbar{display:flex;flex-wrap:wrap;gap:10px 12px;align-items:center;background:rgba(15,24,43,.72);border:1px solid var(--line);border-radius:12px;padding:10px 12px;margin-bottom:14px;position:sticky;top:8px;z-index:20;backdrop-filter:blur(8px)}
.toolbar input[type=search],.toolbar select{background:#0a1222;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:7px 10px;font-family:inherit;font-size:13px;outline:none}
.toolbar input[type=search]{min-width:240px;flex:1 1 260px}
.toolbar input[type=search]:focus,.toolbar select:focus{border-color:rgba(56,189,248,.65);box-shadow:0 0 0 3px rgba(56,189,248,.12)}
.toolbar label{color:var(--muted);font-size:12.5px;display:flex;align-items:center;gap:6px;cursor:pointer;user-select:none}
.legend{display:flex;align-items:center;gap:8px;margin-left:auto;color:var(--muted);font-size:11.5px;white-space:nowrap}
.grad{width:140px;height:10px;border-radius:99px;border:1px solid var(--line);background:linear-gradient(90deg,#000 0%,#300a6e 20%,#9e0a96 40%,#e63c1e 60%,#ffb200 80%,#ffffe1 100%)}
.layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(340px,430px);gap:14px;align-items:start}
.panel{background:rgba(15,24,43,.86);border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:0 14px 40px rgba(0,0,0,.20)}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line);background:rgba(20,33,56,.65)}
.panel-title{font-weight:700;font-size:14px;letter-spacing:.02em}
.panel-sub{color:var(--muted);font-size:11.5px}
.table-head,.insn-row{display:grid;grid-template-columns:92px minmax(180px,1fr) minmax(150px,210px) 64px 74px 74px;gap:8px;align-items:center;padding:7px 14px}
.table-head{font-size:11px;color:var(--faint);text-transform:uppercase;letter-spacing:.06em;border-bottom:1px solid var(--line);position:sticky;top:0;background:#0f182b;z-index:3}
.table-head .r{text-align:right}
.list{max-height:calc(100vh - 250px);min-height:420px;overflow:auto;scrollbar-width:thin;scrollbar-color:rgba(148,163,184,.35) transparent}
.insn-row{border-left:3px solid transparent;border-bottom:1px solid rgba(148,163,184,.065);cursor:pointer;transition:background .12s ease,border-color .12s ease;min-height:46px}
.insn-row:hover{background:rgba(56,189,248,.065)}
.insn-row.selected{border-left-color:var(--accent);box-shadow:inset 0 0 0 1px rgba(125,211,252,.45);background:rgba(56,189,248,.11)}
.addr{font-family:var(--mono);font-size:12px;color:#a5b7d1;white-space:nowrap}
.codecol{min-width:0}
.asm{font-family:var(--mono);font-size:12.5px;color:#f1f5f9;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.subline{display:flex;gap:8px;margin-top:2px;font-size:10.5px;color:var(--faint);min-width:0}
.fn{color:#7dd3fc;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:180px}
.lineno{font-family:var(--mono);white-space:nowrap}
.heatcell{display:flex;flex-direction:column;gap:4px;align-items:flex-end}
.heatbar{width:100%;height:6px;background:rgba(148,163,184,.12);border-radius:99px;overflow:hidden}
.heatbar>i{display:block;height:100%;border-radius:99px;min-width:2px}
.heatval{font-family:var(--mono);font-size:11.5px;color:#f1f5f9;white-space:nowrap}
.num{font-family:var(--mono);font-size:11.5px;color:#cbd5e1;text-align:right;white-space:nowrap}
.pct .num{color:#fde68a}
.side{position:sticky;top:76px;display:flex;flex-direction:column;gap:14px}
.canvas-wrap{position:relative;padding:14px 14px 6px;background:linear-gradient(180deg,rgba(8,14,27,.5),rgba(8,14,27,.25))}
canvas#heatCanvas{display:block;width:100%;height:auto;aspect-ratio:1/1;border-radius:10px;border:1px solid rgba(148,163,184,.18);background:#0a1222;cursor:crosshair}
.tip{position:absolute;pointer-events:none;display:none;max-width:300px;background:rgba(8,14,27,.96);border:1px solid rgba(125,211,252,.35);border-radius:9px;padding:9px 11px;font-size:11.5px;line-height:1.55;box-shadow:0 10px 30px rgba(0,0,0,.45);z-index:8;color:#e2e8f0}
.tip .t-title{font-family:var(--mono);color:#f8fafc;font-weight:700;white-space:normal;word-break:break-word}
.tip .t-sub{color:var(--muted);font-family:var(--mono);margin-top:2px}
.tip .t-row{color:#bae6fd}
.canvas-caption{padding:0 14px 12px;color:var(--faint);font-size:11px;line-height:1.55}
.detail{padding:14px}
.detail-empty{color:var(--muted);font-size:12.5px;line-height:1.7}
.detail-title{font-family:var(--mono);font-size:14px;font-weight:700;color:#f8fafc;word-break:break-word;line-height:1.5}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 12px}
.chip{font-family:var(--mono);font-size:11px;color:#cbd5e1;background:rgba(148,163,184,.11);border:1px solid rgba(148,163,184,.12);border-radius:999px;padding:2px 8px}
.chip.cyan{color:#a5f3fc;border-color:rgba(56,189,248,.28);background:rgba(56,189,248,.10)}
.dstats{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:12px}
.dstat{background:rgba(8,14,27,.55);border:1px solid var(--line);border-radius:9px;padding:8px 10px}
.dstat .k{font-size:10.5px;color:var(--muted)}
.dstat .v{font-family:var(--mono);font-size:13px;font-weight:700;margin-top:2px;color:#f8fafc;word-break:break-all}
.section-label{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--faint);margin:12px 0 6px;font-weight:700}
.ranges{display:flex;flex-direction:column;gap:6px;max-height:200px;overflow:auto}
.range{background:rgba(8,14,27,.55);border:1px solid var(--line);border-radius:9px;padding:7px 9px}
.range .rr-top{display:flex;justify-content:space-between;gap:8px;font-family:var(--mono);font-size:11.5px;color:#e0f2fe}
.range .rr-sub{font-family:var(--mono);font-size:10.5px;color:var(--muted);margin-top:3px;line-height:1.5}
.note{font-size:11px;color:var(--faint);line-height:1.55;margin-top:8px}
.misc-panel{margin-top:14px}
.misc-table{width:100%;border-collapse:collapse}
.misc-table th{font-size:10.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--faint);font-weight:600;text-align:right;padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap}
.misc-table th:first-child,.misc-table th:nth-child(2){text-align:left}
.misc-table td{padding:8px 12px;border-bottom:1px solid rgba(148,163,184,.06);font-size:12px;vertical-align:middle}
.misc-table tr{cursor:pointer}
.misc-table tr:hover{background:rgba(56,189,248,.06)}
.misc-table tr.selected{background:rgba(56,189,248,.11);box-shadow:inset 3px 0 0 var(--accent)}
.misc-table td.num,.misc-table th.num{text-align:right;font-family:var(--mono)}
.misc-label{display:flex;flex-direction:column;gap:1px}
.misc-label b{font-weight:600;color:#e2e8f0}
.misc-label span{font-size:10.5px;color:var(--faint);font-family:var(--mono)}
.kind{font-size:10.5px;padding:2px 7px;border-radius:999px;border:1px solid var(--line);color:#cbd5e1;background:rgba(148,163,184,.08);white-space:nowrap}
.kind.guard{color:#fde68a;border-color:rgba(250,204,21,.25)}
.kind.service{color:#a5f3fc;border-color:rgba(56,189,248,.25)}
.kind.init{color:#bbf7d0;border-color:rgba(74,222,128,.22)}
.misc-scroll{max-height:310px;overflow:auto}
.foot{margin-top:18px;color:var(--faint);font-size:11px;text-align:center}
.empty-filter{padding:28px;text-align:center;color:var(--muted)}
@media (max-width:1050px){
  .layout{grid-template-columns:1fr}
  .side{position:static}
  .list{max-height:62vh}
  .cards{grid-template-columns:repeat(2,1fr)}
  .legend{margin-left:0}
}
@media (max-width:700px){
  .page{padding:16px 12px 32px}
  .table-head,.insn-row{grid-template-columns:78px minmax(120px,1fr) 96px 54px}
  .col-chars,.col-avg{display:none}
  .table-head .h-chars,.table-head .h-avg{display:none}
}
</style>
</head>
<body>
<div class="page">
  <header class="hero">
    <div>
      <div class="eyebrow">ASM HEATMAP</div>
      <h1>汇编代码热力图</h1>
      <div class="meta" id="meta"></div>
    </div>
    <div class="cards" id="cards"></div>
  </header>

  <div class="toolbar">
    <input id="search" type="search" placeholder="搜索地址 / 指令 / 函数…">
    <select id="sort">
      <option value="addr">按地址顺序</option>
      <option value="hot">按热力从高到低</option>
      <option value="cold">按热力从低到高</option>
      <option value="avg">按平均执行次数</option>
    </select>
    <label><input id="hideZero" type="checkbox">隐藏未生成代码的指令</label>
    <div class="legend"><span>低</span><span class="grad"></span><span>高（log）</span></div>
  </div>

  <div class="layout">
    <section class="panel">
      <div class="panel-head">
        <div><div class="panel-title">汇编指令</div><div class="panel-sub" id="listSub"></div></div>
        <div class="panel-sub" id="listCount"></div>
      </div>
      <div class="table-head">
        <div>地址</div><div>汇编指令 / 函数</div>
        <div class="r">热力（BF 步数）</div>
        <div class="r">占比</div>
        <div class="r h-chars">BF 字符</div>
        <div class="r h-avg">均次</div>
      </div>
      <div class="list" id="asmList"></div>
    </section>

    <aside class="side">
      <section class="panel">
        <div class="panel-head">
          <div><div class="panel-title">代码热力位置</div>
          <div class="panel-sub">BF 指令网格 · 悬停查看 · 点击定位</div></div>
          <div class="panel-sub" id="gridInfo"></div>
        </div>
        <div class="canvas-wrap" id="canvasWrap">
          <canvas id="heatCanvas" width="640" height="640"></canvas>
          <div class="tip" id="tip"></div>
        </div>
        <div class="canvas-caption" id="canvasCaption"></div>
      </section>
      <section class="panel">
        <div class="panel-head"><div class="panel-title">指令详情</div></div>
        <div class="detail" id="detail"></div>
      </section>
    </aside>
  </div>

  <section class="panel misc-panel">
    <div class="panel-head">
      <div><div class="panel-title">编译器生成的开销区域</div>
      <div class="panel-sub">基本块守卫、外层调度、动态访存服务与系统调用引擎</div></div>
      <div class="panel-sub" id="miscCount"></div>
    </div>
    <div class="misc-scroll">
      <table class="misc-table">
        <thead><tr>
          <th>区域</th><th>类型</th><th class="num">热力（BF 步数）</th>
          <th class="num">占比</th><th class="num">BF 字符</th><th class="num">均次</th>
        </tr></thead>
        <tbody id="miscBody"></tbody>
      </table>
    </div>
  </section>

  <div class="foot">由 bfvmn 编译链的确定性映射生成：BF 区间与汇编指令一一对应；报告自包含，可离线打开。</div>
</div>

<script id="heatmap-data" type="application/json">__DATA_JSON__</script>
<script>
(function(){
  const D = JSON.parse(document.getElementById('heatmap-data').textContent);
  const N = D.bf_commands || 0;
  const W = D.grid_w || 1, H = D.grid_h || 1;
  const STOPS = [
    [0.00, [0,0,0]],
    [0.20, [48,10,110]],
    [0.40, [158,10,150]],
    [0.60, [230,60,30]],
    [0.80, [255,178,0]],
    [1.00, [255,255,225]]
  ];
  function clamp01(x){ return x < 0 ? 0 : x > 1 ? 1 : x; }
  function palette(t){
    t = clamp01(t);
    for (let i = 0; i < STOPS.length - 1; i++){
      const a = STOPS[i], b = STOPS[i+1];
      if (t <= b[0]){
        const u = (t - a[0]) / (b[0] - a[0] || 1);
        return [Math.round(a[1][0]+(b[1][0]-a[1][0])*u),
                Math.round(a[1][1]+(b[1][1]-a[1][1])*u),
                Math.round(a[1][2]+(b[1][2]-a[1][2])*u)];
      }
    }
    return STOPS[STOPS.length-1][1].slice();
  }
  function rgbCss(c){ return 'rgb(' + c[0] + ',' + c[1] + ',' + c[2] + ')'; }
  function rgba(c,a){ return 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + a + ')'; }
  function esc(s){
    return String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({
      '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
    })[ch]);
  }
  function fmt(n){ return (n || 0).toLocaleString('en-US'); }
  function fmtCompact(n){
    n = n || 0;
    if (n >= 1e12) return (n / 1e12).toFixed(2) + 'T';
    if (n >= 1e9) return (n / 1e9).toFixed(2) + 'G';
    if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
    return String(n);
  }

  let maxExec = 1, maxAvg = 1;
  D.rows.forEach(r => { if (r.exec > maxExec) maxExec = r.exec; if (r.avg > maxAvg) maxAvg = r.avg; });
  D.misc.forEach(r => { if (r.exec > maxExec) maxExec = r.exec; if (r.avg > maxAvg) maxAvg = r.avg; });
  const logMaxExec = Math.log1p(maxExec);
  const logMaxAvg = Math.log1p(maxAvg);
  function heatExecT(v){ return v > 0 ? Math.log1p(v) / logMaxExec : 0; }
  function heatAvgT(v){ return v > 0 ? Math.log1p(v) / logMaxAvg : 0; }

  // ---- Header info ----
  const st = D.stats || {};
  document.getElementById('meta').innerHTML =
    '<span>源文件 <code>' + esc(D.source) + '</code></span>' +
    '<span>入口 <code>' + esc(D.entry || '—') + '</code></span>' +
    '<span>程序 <code>' + esc(D.program) + '</code></span>';
  const totalSteps = st.steps || 1;
  let hotRow = null;
  D.rows.forEach(r => { if (!hotRow || r.exec > hotRow.exec) hotRow = r; });
  let hotFunc = {};
  D.rows.forEach(r => {
    const key = r.symbol || '(未命名)';
    hotFunc[key] = (hotFunc[key] || 0) + r.exec;
  });
  let hotFuncName = '—', hotFuncExec = 0;
  Object.keys(hotFunc).forEach(k => { if (hotFunc[k] > hotFuncExec){ hotFuncExec = hotFunc[k]; hotFuncName = k; } });
  const cards = [
    ['BF 指令数', fmt(N), '原始 BF 指令字符总数'],
    ['总步数', fmt(st.steps || 0), '逐字符执行次数之和'],
    ['运行耗时', (st.wall_seconds || st.run_seconds || 0).toFixed(3) + ' s', 'load ' + (st.load_seconds||0).toFixed(2) + ' s · parse ' + (st.parse_seconds||0).toFixed(2) + ' s'],
    ['热点函数', hotFuncName, (hotFuncExec ? (hotFuncExec / totalSteps * 100).toFixed(1) + '% · ' + fmtCompact(hotFuncExec) + ' 步' : '—')]
  ];
  document.getElementById('cards').innerHTML = cards.map(c =>
    '<div class="card"><div class="k">' + esc(c[0]) + '</div><div class="v">' + esc(c[1]) +
    '</div><div class="s" title="' + esc(c[2]) + '">' + esc(c[2]) + '</div></div>').join('');

  // ---- Region index + flat range table ----
  const regionById = new Map();
  const flat = [];
  function addFlat(s, e, rid){
    flat.push({s:s, e:e, rid:rid});
  }
  D.rows.forEach(r => {
    if (r.region_id == null) return;
    const reg = {
      id: r.region_id, sel: 'asm:' + r.index, isAsm: true,
      title: r.asm, label: r.asm, addr_hex: r.addr_hex, line: r.line,
      symbol: r.symbol, exec: r.exec, chars: r.chars, avg: r.avg,
      ranges: r.ranges || [], region_id: r.region_id
    };
    if (!regionById.has(r.region_id)) {
      regionById.set(r.region_id, reg);
      (r.ranges || []).forEach(rg => addFlat(rg[0], rg[1], r.region_id));
    }
  });
  D.misc.forEach(m => {
    const reg = {
      id: m.id, sel: 'misc:' + m.id, isAsm: false,
      title: m.label, label: m.label, addr_hex: m.addr_hex, line: m.line,
      symbol: m.symbol, exec: m.exec, chars: m.chars, avg: m.avg,
      ranges: m.ranges || [], kind: m.kind, region_id: m.id
    };
    if (!regionById.has(m.id)) {
      regionById.set(m.id, reg);
      (m.ranges || []).forEach(rg => addFlat(rg[0], rg[1], m.id));
    }
  });
  flat.sort((a, b) => a.s - b.s || a.e - b.e);
  function findRange(idx){
    let lo = 0, hi = flat.length - 1;
    while (lo <= hi){
      const mid = (lo + hi) >> 1;
      const f = flat[mid];
      if (idx < f.s) hi = mid - 1;
      else if (idx >= f.e) lo = mid + 1;
      else return f;
    }
    return null;
  }
  document.getElementById('gridInfo').textContent = W + ' × ' + H;
  document.getElementById('canvasCaption').textContent =
    'BF 指令按每行 ' + fmt(W) + ' 格（自动近似正方形）排列；颜色为区域平均每字符执行次数的 log 归一化。' +
    ' 悬停查看所在汇编指令，点击可锁定高亮，左侧点击指令也会在此标出对应 BF 区间。';

  // ---- List rendering ----
  const state = {query:'', sort:'addr', hideZero:false, selected:null, selectedReg:null};
  const listEl = document.getElementById('asmList');
  const listCount = document.getElementById('listCount');
  function filteredRows(){
    const q = state.query.trim().toLowerCase();
    let rows = D.rows.filter(r => {
      if (state.hideZero && !r.chars) return false;
      if (!q) return true;
      return (r.addr_hex + ' ' + r.asm + ' ' + (r.symbol || '') + ' L' + r.line).toLowerCase().includes(q);
    });
    if (state.sort === 'hot') rows = rows.slice().sort((a,b) => b.exec - a.exec || a.index - b.index);
    else if (state.sort === 'cold') rows = rows.slice().sort((a,b) => a.exec - b.exec || a.index - b.index);
    else if (state.sort === 'avg') rows = rows.slice().sort((a,b) => b.avg - a.avg || a.index - b.index);
    else rows = rows.slice().sort((a,b) => a.index - b.index);
    return rows;
  }
  function renderList(){
    const rows = filteredRows();
    listCount.textContent = rows.length + ' / ' + D.rows.length + ' 条指令';
    if (!rows.length){
      listEl.innerHTML = '<div class="empty-filter">没有匹配的指令</div>';
      return;
    }
    const parts = [];
    for (const r of rows){
      const pct = totalSteps > 0 ? r.exec / totalSteps * 100 : 0;
      const t = heatExecT(r.exec);
      const col = palette(t);
      const barW = r.exec > 0 ? Math.max(2, t * 100) : 0;
      const sel = state.selected === ('asm:' + r.index) ? ' selected' : '';
      const bg = r.exec > 0 ? 'background:linear-gradient(90deg,' + rgba(col, .14) + ',rgba(0,0,0,0) 58%);' : '';
      parts.push(
        '<div class="insn-row' + sel + '" data-sel="asm:' + r.index + '" data-rid="' + (r.region_id == null ? '' : r.region_id) + '" style="' + bg + '">' +
          '<div class="addr">' + esc(r.addr_hex) + '</div>' +
          '<div class="codecol">' +
            '<div class="asm" title="' + esc(r.asm) + '">' + esc(r.asm) + '</div>' +
            '<div class="subline"><span class="fn" title="' + esc(r.symbol || '') + '">' + esc(r.symbol || '—') + '</span>' +
            '<span class="lineno">L' + esc(r.line) + '</span>' +
            (r.chars ? '<span>BF #' + fmt(r.ranges[0][0]) + '</span>' : '<span>无生成代码</span>') + '</div>' +
          '</div>' +
          '<div class="heatcell">' +
            '<div class="heatbar"><i style="width:' + barW.toFixed(1) + '%;background:' + rgbCss(col) + '"></i></div>' +
            '<span class="heatval">' + (r.exec ? fmtCompact(r.exec) : '0') + '</span>' +
          '</div>' +
          '<div class="num pct">' + (r.exec ? pct.toFixed(2) + '%' : '—') + '</div>' +
          '<div class="num col-chars">' + (r.chars ? fmt(r.chars) : '—') + '</div>' +
          '<div class="num col-avg">' + (r.chars ? '×' + fmt(Math.round(r.avg)) : '—') + '</div>' +
        '</div>');
    }
    listEl.innerHTML = parts.join('');
  }
  function ensureSelectedVisible(){
    if (!state.selected) return;
    const el = listEl.querySelector('[data-sel="' + state.selected + '"]');
    if (el) el.scrollIntoView({block:'nearest'});
  }

  // ---- Canvas: BF heatmap thumbnail ----
  const canvas = document.getElementById('heatCanvas');
  const ctx = canvas.getContext('2d', {willReadFrequently:true});
  const S = canvas.width;
  const wrap = document.getElementById('canvasWrap');
  const tip = document.getElementById('tip');
  const PAD_RGB = [11, 18, 32];
  const ZERO_RGB = [0, 0, 0];
  let baseImage = null;

  function projectRange(reg){
    return (reg && reg.ranges) ? reg.ranges : [];
  }
  function buildBase(){
    const img = ctx.createImageData(S, S);
    const data = img.data;
    const xsFrac = [0.25, 0.75];
    for (let y = 0; y < S; y++){
      const ry0 = Math.floor((y + 0.25) * H / S);
      const ry1 = Math.floor((y + 0.75) * H / S);
      const ys = (ry0 === ry1) ? [ry0] : [ry0, ry1];
      for (let x = 0; x < S; x++){
        const cx0 = Math.floor((x + 0.25) * W / S);
        const cx1 = Math.floor((x + 0.75) * W / S);
        const xs = (cx0 === cx1) ? [cx0] : [cx0, cx1];
        let found = false, best = 0;
        for (const yy of ys){
          for (const xx of xs){
            const idx = yy * W + xx;
            if (idx >= N) continue;
            const f = findRange(idx);
            if (f){
              found = true;
              const reg = regionById.get(f.rid);
              if (reg && reg.avg > best) best = reg.avg;
            }
          }
        }
        let rgb = PAD_RGB;
        if (found){
          rgb = best > 0 ? palette(heatAvgT(best)) : ZERO_RGB;
        }
        const o = (y * S + x) * 4;
        data[o] = rgb[0]; data[o+1] = rgb[1]; data[o+2] = rgb[2]; data[o+3] = 255;
      }
    }
    baseImage = img;
  }
  function drawBase(){
    if (!baseImage) buildBase();
    ctx.putImageData(baseImage, 0, 0);
    redrawHighlight();
  }
  function redrawHighlight(){
    const sel = state.selectedReg;
    if (!sel) return;
    const ranges = projectRange(sel);
    if (!ranges.length) return;
    ctx.save();
    ctx.lineJoin = 'round';
    for (const rg of ranges){
      const s = rg[0], e = rg[1];
      if (e <= s) continue;
      const r0 = Math.floor(s / W), c0 = s % W;
      const last = e - 1;
      const r1 = Math.floor(last / W), c1 = last % W;
      const x0 = (c0 / W) * S, x1 = ((c1 + 1) / W) * S;
      const y0 = (r0 / H) * S, y1 = ((r1 + 1) / H) * S;
      const rects = [];
      if (r0 === r1){
        rects.push([x0, y0, Math.max(2, x1 - x0), Math.max(2, y1 - y0)]);
      } else {
        rects.push([x0, y0, Math.max(2, S - x0), Math.max(2, (r0 + 1) * S / H - y0)]);
        if (r1 > r0 + 1) rects.push([0, (r0 + 1) * S / H, S, Math.max(1, r1 * S / H - (r0 + 1) * S / H)]);
        rects.push([0, r1 * S / H, Math.max(2, x1), Math.max(2, (r1 + 1) * S / H - r1 * S / H)]);
      }
      for (const q of rects){
        let rx = q[0], ry = q[1], rw = q[2], rh = q[3];
        if (rw < 4){ rx -= (4 - rw) / 2; rw = 4; }
        if (rh < 4){ ry -= (4 - rh) / 2; rh = 4; }
        ctx.fillStyle = 'rgba(125,211,252,.36)';
        ctx.fillRect(rx, ry, rw, rh);
        ctx.strokeStyle = 'rgba(240,249,255,.98)';
        ctx.lineWidth = 1.8;
        ctx.strokeRect(rx + .9, ry + .9, Math.max(0, rw - 1.8), Math.max(0, rh - 1.8));
      }
    }
    ctx.restore();
  }

  function canvasIndex(evt){
    const rect = canvas.getBoundingClientRect();
    const x = Math.min(rect.width - 1, Math.max(0, evt.clientX - rect.left));
    const y = Math.min(rect.height - 1, Math.max(0, evt.clientY - rect.top));
    const col = Math.min(W - 1, Math.floor(x / rect.width * W));
    const row = Math.min(H - 1, Math.floor(y / rect.height * H));
    const idx = row * W + col;
    return {idx: idx, row: row, col: col, rect: rect, x: x, y: y};
  }
  function showTip(evt, f, h){
    if (!f){
      tip.style.display = 'none';
      return;
    }
    const reg = regionById.get(f.rid);
    if (!reg){ tip.style.display = 'none'; return; }
    const idx = h.idx;
    tip.innerHTML =
      '<div class="t-title">' + esc(reg.isAsm ? reg.asm : reg.label) + '</div>' +
      '<div class="t-sub">' + esc((reg.addr_hex ? reg.addr_hex + ' · ' : '') + (reg.symbol || '')) + '</div>' +
      '<div class="t-row">BF #' + fmt(idx) + ' · 行 ' + h.row + ' 列 ' + h.col + '</div>' +
      '<div>热力 ' + fmt(reg.exec) + ' 步 · 均次 ×' + fmt(Math.round(reg.avg)) + '</div>';
    tip.style.display = 'block';
    const wrapRect = wrap.getBoundingClientRect();
    let left = evt.clientX - wrapRect.left + 14;
    let top = evt.clientY - wrapRect.top + 14;
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    if (left + tw > wrapRect.width - 6) left = evt.clientX - wrapRect.left - tw - 12;
    if (top + th > wrapRect.height - 6) top = evt.clientY - wrapRect.top - th - 12;
    tip.style.left = Math.max(6, left) + 'px';
    tip.style.top = Math.max(6, top) + 'px';
  }
  canvas.addEventListener('mousemove', evt => {
    const h = canvasIndex(evt);
    if (h.idx >= N){ showTip(evt, null, h); return; }
    showTip(evt, findRange(h.idx), h);
  });
  canvas.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
  canvas.addEventListener('click', evt => {
    const h = canvasIndex(evt);
    if (h.idx >= N) return;
    const f = findRange(h.idx);
    if (!f) return;
    const reg = regionById.get(f.rid);
    if (!reg) return;
    selectSelection(reg.sel, true);
  });

  // ---- Details and selection ----
  function coordOf(idx){
    return {row: Math.floor(idx / W), col: idx % W};
  }
  function renderDetail(reg){
    const el = document.getElementById('detail');
    if (!reg){
      el.innerHTML = '<div class="detail-empty">点击左侧汇编指令，或在上方热力图中悬停/点击，查看该条汇编代码对应的 BF 热力区间与网格坐标。</div>';
      return;
    }
    const pct = totalSteps > 0 ? reg.exec / totalSteps * 100 : 0;
    const chips = [];
    if (reg.addr_hex) chips.push('<span class="chip cyan">' + esc(reg.addr_hex) + '</span>');
    if (reg.line) chips.push('<span class="chip">.s 第 ' + esc(reg.line) + ' 行</span>');
    if (reg.symbol) chips.push('<span class="chip">' + esc(reg.symbol) + '</span>');
    if (!reg.isAsm) chips.push('<span class="chip">编译器生成</span>');
    const ranges = reg.ranges || [];
    const rangeHtml = ranges.length ? ranges.map(rg => {
      const s = rg[0], e = rg[1];
      const len = e - s;
      const a = coordOf(s), b = coordOf(e - 1);
      return '<div class="range"><div class="rr-top"><span>BF #' + fmt(s) + ' – #' + fmt(e - 1) + '</span>' +
        '<span>' + fmt(len) + ' 字符</span></div>' +
        '<div class="rr-sub">行 ' + a.row + ' 列 ' + a.col + ' → 行 ' + b.row + ' 列 ' + b.col + '</div></div>';
    }).join('') : '<div class="detail-empty">该指令未生成 BF 代码（例如被优化掉的空操作），没有代码热力位置。</div>';
    el.innerHTML =
      '<div class="detail-title">' + esc(reg.isAsm ? reg.asm : reg.label) + '</div>' +
      '<div class="chips">' + chips.join('') + '</div>' +
      '<div class="dstats">' +
        '<div class="dstat"><div class="k">热力（BF 步数）</div><div class="v">' + fmt(reg.exec) + '</div></div>' +
        '<div class="dstat"><div class="k">占总步数</div><div class="v">' + (reg.exec ? pct.toFixed(2) + '%' : '—') + '</div></div>' +
        '<div class="dstat"><div class="k">生成 BF 字符</div><div class="v">' + (reg.chars ? fmt(reg.chars) : '—') + '</div></div>' +
        '<div class="dstat"><div class="k">平均每字符执行次数</div><div class="v">' + (reg.chars ? '×' + fmt(Math.round(reg.avg)) : '—') + '</div></div>' +
      '</div>' +
      '<div class="section-label">代码热力区间</div>' +
      '<div class="ranges">' + rangeHtml + '</div>' +
      '<div class="note">网格按每行 ' + fmt(W) + ' 格（自动近似正方形）排列，行/列从 0 开始；' +
      '起点格序号 = 行 × ' + fmt(W) + ' + 列。bfr 的 code.bmp 使用同一网格（BMP 自底向上存储）。</div>';
  }
  function highlightListSelection(){
    listEl.querySelectorAll('.insn-row.selected').forEach(el => el.classList.remove('selected'));
    if (!state.selected) return;
    const el = listEl.querySelector('[data-sel="' + state.selected + '"]');
    if (el) el.classList.add('selected');
    document.querySelectorAll('.misc-table tr.selected').forEach(el => el.classList.remove('selected'));
    if (state.selected.startsWith('misc:')){
      const id = state.selected.slice(5);
      const tr = document.querySelector('.misc-table tr[data-sel="misc:' + id + '"]');
      if (tr) tr.classList.add('selected');
    }
  }
  function selectSelection(sel, fromCanvas){
    state.selected = sel;
    state.selectedReg = null;
    if (sel && sel.startsWith('asm:')){
      const idx = Number(sel.slice(4));
      const row = D.rows.find(r => r.index === idx);
      if (row && row.region_id != null){
        state.selectedReg = regionById.get(row.region_id) || null;
      }
      if (!state.selectedReg && row){
        state.selectedReg = {
          id: null, sel: sel, isAsm: true, title: row.asm, label: row.asm,
          addr_hex: row.addr_hex, line: row.line, symbol: row.symbol,
          exec: row.exec, chars: row.chars, avg: row.avg, ranges: []
        };
      }
      if (fromCanvas) ensureSelectedVisible();
    } else if (sel && sel.startsWith('misc:')){
      const id = Number(sel.slice(5));
      state.selectedReg = regionById.get(id) || null;
    }
    highlightListSelection();
    renderDetail(state.selectedReg);
    if (baseImage) drawBase();
  }

  listEl.addEventListener('click', evt => {
    const row = evt.target.closest('.insn-row');
    if (!row) return;
    selectSelection(row.getAttribute('data-sel'), false);
  });

  // ---- Overhead region table ----
  function kindLabel(k){
    return ({init:'初始化', dispatch:'调度', guard:'基本块守卫', mem_load:'动态读服务',
      mem_store:'动态写服务', linux_service:'系统调用', other:'其他'})[k] || k;
  }
  function kindClass(k){
    if (k === 'guard') return 'guard';
    if (k === 'init') return 'init';
    if (k === 'mem_load' || k === 'mem_store' || k === 'linux_service' || k === 'dispatch') return 'service';
    return '';
  }
  function renderMisc(){
    document.getElementById('miscCount').textContent = D.misc.length + ' 个区域';
    if (!D.misc.length){
      document.getElementById('miscBody').innerHTML = '<tr><td colspan="6" style="color:var(--muted)">无</td></tr>';
      return;
    }
    document.getElementById('miscBody').innerHTML = D.misc.map(m => {
      const pct = totalSteps > 0 ? m.exec / totalSteps * 100 : 0;
      const sub = [m.addr_hex, m.symbol].filter(Boolean).join(' · ');
      return '<tr data-sel="misc:' + m.id + '">' +
        '<td><div class="misc-label"><b>' + esc(m.label) + '</b><span>' + esc(sub) + '</span></div></td>' +
        '<td><span class="kind ' + kindClass(m.kind) + '">' + esc(kindLabel(m.kind)) + '</span></td>' +
        '<td class="num">' + fmt(m.exec) + '</td>' +
        '<td class="num">' + (m.exec ? pct.toFixed(2) + '%' : '—') + '</td>' +
        '<td class="num">' + (m.chars ? fmt(m.chars) : '—') + '</td>' +
        '<td class="num">' + (m.chars ? '×' + fmt(Math.round(m.avg)) : '—') + '</td>' +
      '</tr>';
    }).join('');
  }
  document.getElementById('miscBody').addEventListener('click', evt => {
    const tr = evt.target.closest('tr[data-sel]');
    if (!tr) return;
    selectSelection(tr.getAttribute('data-sel'), false);
  });

  // ---- Interaction bindings ----
  const searchEl = document.getElementById('search');
  searchEl.addEventListener('input', () => {
    state.query = searchEl.value;
    renderList();
    highlightListSelection();
  });
  document.getElementById('sort').addEventListener('change', evt => {
    state.sort = evt.target.value;
    renderList();
    highlightListSelection();
  });
  document.getElementById('hideZero').addEventListener('change', evt => {
    state.hideZero = evt.target.checked;
    renderList();
    highlightListSelection();
  });

  renderList();
  renderMisc();
  renderDetail(null);
  drawBase();
})();
</script>
</body>
</html>
"""
