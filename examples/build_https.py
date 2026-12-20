#!/usr/bin/env python3
"""Build the socket-based HTTPS example with the upstream BearSSL source."""

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bearssl", type=Path, help="unpacked BearSSL 0.6 source directory")
    parser.add_argument("--rsa-progress", type=int, default=1,
                        help="report every N RSA exponent windows (0: start/finish only)")
    parser.add_argument("-o", "--output", type=Path, default=Path(
        "build/https_client.exe" if os.name == "nt" else "build/https_client"))
    args = parser.parse_args()
    if args.rsa_progress < 0:
        parser.error("--rsa-progress must be non-negative")
    bearssl = args.bearssl.resolve()
    include = bearssl / "inc"
    source = Path(__file__).with_name("https_client.c").resolve()
    sources = [*sorted((bearssl / "src").rglob("*.c")),
               Path(__file__).with_name("https_rsa_debug.c").resolve()]
    if not sources or not (include / "bearssl.h").is_file():
        parser.error("the BearSSL directory must contain inc/bearssl.h and src/*.c")
    cc = os.environ.get("BFVMN_CC", "gcc").strip()
    msvc = Path(cc).name.lower() in ("cl", "cl.exe")
    args.output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as directory:
        def compile_object(item):
            number, path = item
            obj = Path(directory) / f"{number}{'.obj' if msvc else '.o'}"
            if msvc:
                command = [cc, "/nologo", "/O1", "/Gy", "/Gw", "/c", f"/I{include}",
                           f"/I{bearssl / 'src'}", f"/I{Path(__file__).parent}",
                           f"/DHTTPS_RSA_PROGRESS_INTERVAL={args.rsa_progress}",
                           f"/Fo{obj}", str(path)]
            else:
                command = [cc, "-Os", "-ffunction-sections", "-fdata-sections",
                           "-I", str(include), "-I", str(bearssl / "src"),
                           "-I", str(Path(__file__).parent),
                           f"-DHTTPS_RSA_PROGRESS_INTERVAL={args.rsa_progress}",
                           "-c", str(path), "-o", str(obj)]
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
            return obj.name

        with ThreadPoolExecutor(max_workers=4) as pool:
            objects = list(pool.map(compile_object, enumerate(sources)))
        if msvc:
            archive = Path(directory) / "bearssl.lib"
            archive_command = ["lib", "/nologo", f"/out:{archive.name}", *objects]
            link_command = [cc, "/nologo", "/std:c11", "/O1", "/Gy", "/Gw", "/W4",
                            "/D_CRT_SECURE_NO_WARNINGS", f"/I{include}",
                            f"/I{Path(__file__).parent}",
                            f"/DHTTPS_RSA_PROGRESS_INTERVAL={args.rsa_progress}",
                            f"/Fo{Path(directory) / 'client.obj'}", f"/Fe{args.output}",
                            str(source), str(archive), "ws2_32.lib", "advapi32.lib",
                            "/link", "/OPT:REF"]
        else:
            archive = Path(directory) / "libbearssl.a"
            archive_command = ["ar", "rcs", archive.name, *objects]
            libraries = ["-lws2_32", "-ladvapi32"] if os.name == "nt" else []
            link_command = [cc, "-std=c99", "-Os", "-Wall", "-Wextra", "-ffunction-sections",
                            "-fdata-sections", "-I", str(include),
                            "-I", str(Path(__file__).parent),
                            f"-DHTTPS_RSA_PROGRESS_INTERVAL={args.rsa_progress}",
                            str(source), str(archive),
                            *libraries, "-Wl,--gc-sections", "-o", str(args.output)]
        subprocess.run(archive_command, cwd=directory, check=True)
        subprocess.run(link_command, check=True)
    print(args.output)


if __name__ == "__main__":
    main()
