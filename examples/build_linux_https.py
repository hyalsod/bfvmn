#!/usr/bin/env python3
"""Build a socket-based RV32 HTTPS client and lower it to Brainfuck."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compiler import find_gcc, stage1_to_bfc
from rv32i_to_s1 import RV32Compiler


def read_linked_image(path):
    elf = path.read_bytes()
    if elf[:7] != b"\x7fELF\x01\x01\x01" or struct.unpack_from("<HH", elf, 16) != (2, 243):
        raise ValueError("expected a linked, little-endian RISC-V ELF32 executable")
    entry, = struct.unpack_from("<I", elf, 24)
    table, = struct.unpack_from("<I", elf, 32)
    size, count, strings = struct.unpack_from("<HHH", elf, 46)
    headers = [struct.unpack_from("<10I", elf, table + i * size) for i in range(count)]
    names = headers[strings][4]
    sections = {}
    image = bytearray()
    for name, kind, flags, address, offset, length, *_ in headers:
        if not flags & 2 or length == 0:
            continue
        label = elf[names + name:elf.index(0, names + name)].decode("ascii")
        sections[label] = {"addr": address, "size": length, "nobits": kind == 8,
                           "flags": "a" + ("w" if flags & 1 else "") + ("x" if flags & 4 else "")}
        if kind != 8:
            image.extend(bytes(max(0, address + length - len(image))))
            image[address:address + length] = elf[offset:offset + length]
    return image, entry, sections


def write_target(path, args, ca):
    host_header = args.host if args.port == 443 else f"{args.host}:{args.port}"
    request = f"GET {args.path} HTTP/1.0\r\nHost: {host_header}\r\nConnection: close\r\n\r\n"
    port = int.from_bytes(args.port.to_bytes(2, "big"), "little")
    ip = int.from_bytes(args.address.packed, "little")
    lines = [f"#define HTTPS_HOST {json.dumps(args.host)}",
             f"#define HTTPS_REQUEST {json.dumps(request)}",
             f"#define HTTPS_PORT_BE {port}", f"#define HTTPS_IP_BE 0x{ip:08x}u",
             "static const unsigned char https_ca_der[] = {"]
    lines.extend("    " + ",".join(str(b) for b in ca[i:i + 24]) + ","
                 for i in range(0, len(ca), 24))
    path.write_text("\n".join([*lines, "};", ""]), encoding="ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bearssl", type=Path, help="unpacked BearSSL 0.6 source directory")
    parser.add_argument("host", help="DNS name used for both SNI and certificate verification")
    parser.add_argument("address", type=IPv4Address, help="server's IPv4 address")
    parser.add_argument("ca", type=Path, help="trusted root certificate in DER format")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--path", default="/")
    parser.add_argument("--rsa-progress", type=int, default=1,
                        help="report every N RSA exponent windows (0: start/finish only)")
    parser.add_argument("--debug-stderr", action="store_true",
                        help="send guest diagnostics to stderr and reserve stdout for HTTP")
    parser.add_argument("-o", "--output", type=Path, default=Path("build/https.bfc"))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", args.host):
        parser.error("host must be an ASCII DNS name")
    if not 1 <= args.port <= 65535 or not re.fullmatch(r"/[!-~]{0,2047}", args.path) or "#" in args.path:
        parser.error("expected a TCP port and a percent-encoded request path")
    if args.rsa_progress < 0:
        parser.error("--rsa-progress must be non-negative")
    if args.ca.stat().st_size > 8192:
        parser.error("expected a single DER certificate of at most 8192 bytes")
    ca = args.ca.read_bytes()
    if not ca or ca[0] != 0x30:
        parser.error("expected a single DER certificate")
    bearssl = args.bearssl.resolve()
    sources = sorted((bearssl / "src").rglob("*.c"))
    if not sources or not (bearssl / "inc" / "bearssl.h").exists():
        parser.error("the BearSSL directory must contain inc/bearssl.h and src/*.c")
    gcc = find_gcc()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent, prefix="https-") as directory:
        work = Path(directory).resolve()
        write_target(work / "https_target.h", args, ca)
        flags = [str(gcc), "-march=rv32im", "-mabi=ilp32", "-Os", "-ffreestanding",
                 "-ffunction-sections", "-fdata-sections", "-mno-relax", "-msmall-data-limit=0",
                 "-DBR_USE_URANDOM=0", "-DBR_USE_UNIX_TIME=0",
                 f"-DHTTPS_RSA_PROGRESS_INTERVAL={args.rsa_progress}", "-I", str(work),
                 "-I", str(bearssl / "inc"), "-I", str(bearssl / "src")]
        if args.debug_stderr:
            flags.append("-DHTTPS_DEBUG_STDERR")

        def build_object(item):
            i, src = item
            obj = f"{i}.o"
            subprocess.run([*flags, "-c", str(src), "-o", obj], cwd=work, check=True)
            return obj

        print("Building the RV32 guest and BearSSL", flush=True)
        with ThreadPoolExecutor(max_workers=6) as pool:
            objects = list(pool.map(build_object, enumerate([
                ROOT / "examples/linux_https.c",
                ROOT / "examples/https_rsa_debug.c",
                *sources,
            ])))
        script = work / "image.ld"
        script.write_text("""PHDRS { ro PT_LOAD FLAGS(5); rw PT_LOAD FLAGS(6); }
SECTIONS {
  . = 0;
  .text : { *(.text*) } :ro
  .rodata : { *(.rodata*) *(.srodata*) } :ro
  . = ALIGN(16);
  .data : { *(.data*) *(.sdata*) } :rw
  .bss : { *(.bss*) *(.sbss*) *(COMMON) } :rw
}
""", encoding="ascii")
        subprocess.run([*flags, "-nostartfiles", "-Wl,--gc-sections,--no-relax,--entry=main_,-T,image.ld",
                        *objects, "-o", "client.elf"], cwd=work, check=True)
        image, entry, sections = read_linked_image(work / "client.elf")
        compiler = RV32Compiler(image, {}, entry, sections=sections,
                                linux_syscalls=True, ram_bytes=8192)
        source = compiler.gen()
        print(f"Translating {len(image):,} RV32 bytes and {len(source):,} stage1 characters", flush=True)
        s1 = work / "client.s1"
        s1.write_text(source, encoding="ascii")
        size, compressed = stage1_to_bfc(s1, args.output)
        print(f"{args.output}: {size:,} BF commands, {compressed:,} bytes compressed")


if __name__ == "__main__":
    main()
