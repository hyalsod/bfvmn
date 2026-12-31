#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sole entry point for building bfr.

bfr is the Rust project under stage0/bfr. Cargo uses this Python interpreter
to derive word patterns from the stage1 macros and builds the 7-Zip LZMA decoder
(stage0/lzma/LzmaDec.c) and links it into the binary, so this script is the
only place that needs to know how to build the runner; tests, compiler.py and
manual runs all use the resulting `build/bfr.exe` (or `build/bfr` on Unix).

The script runs `cargo build --release` (or debug for `-O0`), copies the
artifact to build/ by default, and supports an explicit output path. It also
rebuilds when the runner, stage1 macros or LZMA sources change.

Usage:
    python stage0/build.py                 # build to build/bfr.exe
    python stage0/build.py -o path/to/exe  # copy elsewhere
    python stage0/build.py -O0             # debug build
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BFR_DIR = HERE / "bfr"
DEFAULT_OUT = ROOT / "build" / ("bfr.exe" if os.name == "nt" else "bfr")
DEFAULT_OPT = "-O3"


def _profile(opt: str) -> str:
    return "debug" if opt == "-O0" else "release"


def _cargo_argv(opt: str) -> list[str]:
    cargo = os.environ.get("CARGO", "cargo")
    argv = [cargo, "build"]
    if _profile(opt) == "release":
        argv.append("--release")
    return argv


def _source_files() -> list[Path]:
    deps = [BFR_DIR / "Cargo.toml", BFR_DIR / "Cargo.lock", BFR_DIR / "build.rs"]
    deps += list((BFR_DIR / "src").rglob("*"))
    deps += list((HERE / "lzma").glob("*"))
    deps += [BFR_DIR / "word_patterns.py"]
    deps += list((ROOT / "stage1").glob("*.py"))
    return [p for p in deps if p.is_file()]


def needs_rebuild(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT) -> bool:
    """Rebuild if out is missing or older than any source file."""
    if not out.exists():
        return True
    t = out.stat().st_mtime
    return any(s.stat().st_mtime > t for s in _source_files())


def build(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT, *, stdout=None) -> Path:
    """Run cargo build and return the artifact path; raises CalledProcessError on failure."""
    subprocess.run(_cargo_argv(opt), cwd=BFR_DIR, check=True, stdout=stdout,
                   env={**os.environ, "BFR_PYTHON": sys.executable})
    exe = "bfr.exe" if os.name == "nt" else "bfr"
    built = BFR_DIR / "target" / _profile(opt) / exe
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, out)
    return out


def ensure(out: Path = DEFAULT_OUT, opt: str = DEFAULT_OPT) -> Path:
    """Build only when needed; return the artifact path."""
    if needs_rebuild(out, opt):
        return build(out, opt)
    return out


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="编译 bfr（cargo release 构建）")
    ap.add_argument("-o", "--output", default=str(DEFAULT_OUT))
    ap.add_argument("-O", "--opt", default=DEFAULT_OPT)
    args = ap.parse_args(argv)
    out = build(Path(args.output), args.opt)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
