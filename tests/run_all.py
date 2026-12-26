#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run every test file under tests/ and summarize results.

Usage:
    python tests/run_all.py

Exits non-zero if any test file fails.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    cases = sorted(HERE.glob("test_*.py"))
    if not cases:
        print("未找到测试文件")
        return 1
    print(f"发现 {len(cases)} 个测试文件\n" + "=" * 62)
    total_ok = total_fail = 0
    failed: list[str] = []

    for c in cases:
        print(f"\n### {c.name}")
        r = subprocess.run([sys.executable, str(c)], capture_output=True,
                           text=True, encoding="utf-8", errors="replace")
        out = (r.stdout or "") + (r.stderr or "")
        # test_e2e.py reports [PASS]/[FAIL] lines, counted separately.
        if "PASS]" in out:
            np = out.count("[PASS]")
            nf = out.count("[FAIL]")
            total_ok += np
            total_fail += nf
            print(f"  {np} passed, {nf} failed (端到端)")
            if r.returncode != 0:
                failed.append(c.name)
            continue
        unittest_count = re.search(r"^Ran (\d+) tests? in ", out, re.M)
        if unittest_count:
            def count(key):
                match = re.search(rf"{key}=(\d+)", out)
                return int(match[1]) if match else 0
            skipped = count('skipped')
            nf = count('failures') + count('errors')
            passed = max(0, int(unittest_count[1]) - skipped - nf)
            total_ok += passed
            total_fail += nf
            print(f"  {passed} passed, {nf} failed, {skipped} skipped")
        for line in out.splitlines():
            if "passed" in line and "failed" in line:
                print("  " + line.strip())
                try:
                    a = line.split("passed")[0].strip().split()[-1]
                    b = line.split("failed")[0].split(",")[-1].strip()
                    total_ok += int(a)
                    total_fail += int(b)
                except (ValueError, IndexError):
                    pass
        if r.returncode != 0:
            failed.append(c.name)
            tail = out.splitlines()[-20:]
            for ln in tail:
                print("  " + ln.strip())

    print("\n" + "=" * 62)
    print(f"总计: {total_ok} 项通过, {total_fail} 项失败")
    if failed:
        print(f"失败的测试文件: {', '.join(failed)}")
        return 1
    print("全部通过  =>  PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
