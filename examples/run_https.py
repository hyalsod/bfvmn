#!/usr/bin/env python3
"""Configure the HTTPS guest environment and run it end to end.

local  : locate/download BearSSL, generate local CA and server certs, add
         RISC-V GCC to PATH, then run examples/run_guest_https.py.
public : configure BearSSL, resolve URL and extract root cert, then build
         with build_linux_https.py and fetch the HTTPS site.
Usage: python examples/run_https.py local|public [options]; see README.md.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

if __package__:
    from .run_guest_https import run_guest
else:
    from run_guest_https import run_guest

ROOT = Path(__file__).resolve().parents[1]
BEARSSL_VERSION = "bearssl-0.6"
BEARSSL_URL = "https://bearssl.org/bearssl-0.6.tar.gz"
GCC_NAMES = ("riscv-none-elf-gcc", "riscv64-unknown-elf-gcc", "riscv32-esp-elf-gcc")
CERT_TYPES = ("rsa", "ec")
RSA_BITS_CHOICES = (1024, 2048, 3072, 4096)
EC_CURVE_NAME = "P-256"
BUILD_INPUTS = (
    "examples/build_linux_https.py",
    "examples/linux_https.c",
    "examples/https_tls.h",
    "examples/https_rsa_debug.c",
    "examples/https_rsa_debug.h",
    "compiler.py",
    "stage1/s1_to_bf.py",
    "stage1/bfcore.py",
    "stage1/bytebf.py",
    "stage1/runtimeops.py",
    "stage1/wordops.py",
    "stage2/rv32i_to_s1.py",
    "stage2/rvasm.py",
)


def is_bearssl_dir(path: Path) -> bool:
    return (path / "inc" / "bearssl.h").is_file() and any((path / "src").glob("*.c"))


def find_bearssl(explicit: Path | None) -> Path:
    candidates = [explicit] if explicit else []
    if os.environ.get("BFVMN_BEARSSL"):
        candidates.append(Path(os.environ["BFVMN_BEARSSL"]))
    candidates += [
        ROOT / "build" / "https-study" / BEARSSL_VERSION,
        ROOT / "old_build" / "https-study" / BEARSSL_VERSION,
        ROOT / BEARSSL_VERSION,
    ]
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if is_bearssl_dir(resolved):
            return resolved
    if explicit:
        raise SystemExit(f"未找到 BearSSL 源码：{explicit}（需要 inc/bearssl.h 和 src/*.c）")

    target = ROOT / "build" / "https-study"
    target.mkdir(parents=True, exist_ok=True)
    archive = target / f"{BEARSSL_VERSION}.tar.gz"
    print(f"bearssl: 下载 {BEARSSL_URL} -> {archive}", flush=True)
    try:
        with urllib.request.urlopen(BEARSSL_URL, timeout=60) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out)
    except (OSError, urllib.error.URLError) as exc:
        raise SystemExit(f"下载 BearSSL 失败（{exc}）；请用 --bearssl 指定本地源码目录") from exc
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(target, filter="data")
    extracted = target / BEARSSL_VERSION
    if not is_bearssl_dir(extracted):
        raise SystemExit(f"BearSSL 压缩包目录结构异常：{target}")
    return extracted.resolve()


def find_gcc() -> Path:
    env = os.environ.get("BFVMN_GCC")
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_dir():
            for name in GCC_NAMES:
                exe = candidate / (name + (".exe" if os.name == "nt" else ""))
                if exe.is_file():
                    return exe.resolve()
        elif candidate.is_file():
            return candidate.resolve()
        raise SystemExit(f"BFVMN_GCC 没有指向可用的 GCC：{env}")
    for base in (ROOT / "build" / "tc", ROOT / "old_build" / "tc"):
        if base.is_dir():
            for name in GCC_NAMES:
                for suffix in ("", ".exe"):
                    for match in sorted(base.rglob(name + suffix)):
                        if match.is_file() and match.parent.name.lower() == "bin":
                            return match.resolve()
    for name in GCC_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    raise SystemExit("未找到 RISC-V GCC：请解压到 build/tc/x/、加入 PATH 或设置 BFVMN_GCC")


def find_runner() -> Path:
    env = os.environ.get("BFR")
    if env:
        candidate = Path(env).expanduser()
        if candidate.is_file():
            return candidate.resolve()
        raise SystemExit(f"BFR 没有指向可执行文件：{env}")
    for name in ("bfr.exe", "bfr"):
        candidate = ROOT / "build" / name
        if candidate.is_file():
            return candidate.resolve()
    print("runner: 未找到 build/bfr，调用 stage0/build.py 构建", flush=True)
    subprocess.run([sys.executable, str(ROOT / "stage0" / "build.py")], cwd=ROOT, check=True)
    for name in ("bfr.exe", "bfr"):
        candidate = ROOT / "build" / name
        if candidate.is_file():
            return candidate.resolve()
    raise SystemExit("stage0/build.py 未生成 bfr 可执行文件")


def ensure_certs(directory: Path, cert_type: str = "rsa",
                 rsa_bits: int = 2048) -> tuple[Path, Path, Path]:
    """Create or reuse the local CA, server certificate and key used by run_guest_https.py."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError as exc:
        raise SystemExit("local 模式需要 cryptography：pip install cryptography") from exc

    if cert_type not in CERT_TYPES:
        raise ValueError(f"unsupported certificate type: {cert_type}")
    if cert_type == "rsa" and rsa_bits not in RSA_BITS_CHOICES:
        raise ValueError(f"unsupported RSA key size: {rsa_bits}")

    directory.mkdir(parents=True, exist_ok=True)
    root_der = directory / f"{cert_type}-root.der"
    leaf_pem = directory / f"{cert_type}-leaf.pem"
    leaf_key = directory / f"{cert_type}-leaf.key"

    def key_matches(key) -> bool:
        if cert_type == "rsa":
            return isinstance(key, rsa.RSAPublicKey) and key.key_size == rsa_bits
        return (isinstance(key, ec.EllipticCurvePublicKey)
                and isinstance(key.curve, ec.SECP256R1))

    def usable() -> bool:
        if not (root_der.is_file() and leaf_pem.is_file() and leaf_key.is_file()):
            return False
        try:
            root = x509.load_der_x509_certificate(root_der.read_bytes())
            leaf = x509.load_pem_x509_certificate(leaf_pem.read_bytes())
            now = datetime.now(timezone.utc)
            if not (root.not_valid_before_utc <= now < root.not_valid_after_utc):
                return False
            if not (leaf.not_valid_before_utc <= now < leaf.not_valid_after_utc):
                return False
            san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            if "localhost" not in san.get_values_for_type(x509.DNSName):
                return False
            leaf.verify_directly_issued_by(root)
            if not key_matches(root.public_key()) or not key_matches(leaf.public_key()):
                return False
            private = serialization.load_pem_private_key(leaf_key.read_bytes(), password=None)
            return private.public_key() == leaf.public_key()
        except Exception:
            return False

    if usable():
        return root_der, leaf_pem, leaf_key

    def make_key():
        if cert_type == "rsa":
            return rsa.generate_private_key(public_exponent=65537, key_size=rsa_bits)
        return ec.generate_private_key(ec.SECP256R1())

    description = f"{rsa_bits}-bit RSA" if cert_type == "rsa" else EC_CURVE_NAME
    print(f"certs: 生成本地 CA 与 localhost 服务器证书（{description}）", flush=True)
    now = datetime.now(timezone.utc)
    root_key = make_key()
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "BFVMN Local Test Root")])
    root_cert = (
        x509.CertificateBuilder()
        .subject_name(root_name).issuer_name(root_name)
        .public_key(root_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(root_key, hashes.SHA256())
    )
    leaf_key_obj = make_key()
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_name).issuer_name(root_name)
        .public_key(leaf_key_obj.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([
            x509.DNSName("localhost"), x509.IPAddress(IPv4Address("127.0.0.1")),
        ]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(root_key, hashes.SHA256())
    )
    root_der.write_bytes(root_cert.public_bytes(serialization.Encoding.DER))
    leaf_pem.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    leaf_key.write_bytes(leaf_key_obj.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return root_der, leaf_pem, leaf_key


def child_env(gcc: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = str(gcc.parent) + os.pathsep + env.get("PATH", "")
    return env


def build_stamp() -> str:
    digest = hashlib.sha256()
    for rel in BUILD_INPUTS:
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update((ROOT / rel).read_bytes())
    return digest.hexdigest()[:16]


def extra_option(extra: list[str], name: str, default: str) -> str:
    value = default
    for index, item in enumerate(extra):
        if item == name and index + 1 < len(extra):
            value = extra[index + 1]
        elif item.startswith(name + "="):
            value = item.split("=", 1)[1]
    return value


def run_local(args: argparse.Namespace, extra: list[str]) -> int:
    bearssl = find_bearssl(args.bearssl)
    gcc = find_gcc()
    runner = find_runner()
    ca, cert, key = ensure_certs(ROOT / "build" / "guest-https-test",
                                 args.cert_type, args.rsa_bits)
    program = ROOT / "build" / "https-debug.bfc"
    stamp_path = program.with_name(program.name + ".stamp")

    command = [
        sys.executable, str(ROOT / "examples" / "run_guest_https.py"),
        "--bearssl", str(bearssl),
        "--cert", str(cert), "--key", str(key), "--root-ca", str(ca),
        "--runner", str(runner),
    ]
    expected_stamp = None
    if "--program" not in extra:
        command += ["--program", str(program)]
        digest = hashlib.sha256()
        digest.update(build_stamp().encode("ascii"))
        digest.update(b"\0")
        digest.update(ca.read_bytes())
        for option, default in (("--host", "127.0.0.1"),
                                ("--port", "18449"),
                                ("--path", "/")):
            digest.update(f"\0{option}={extra_option(extra, option, default)}".encode())
        expected_stamp = digest.hexdigest()
        stale = (not program.is_file() or not stamp_path.is_file()
                 or stamp_path.read_text(encoding="ascii").strip() != expected_stamp)
        if "--rebuild" in extra or stale:
            command.append("--rebuild")
    command += extra
    result = subprocess.run(command, cwd=ROOT, env=child_env(gcc))
    if result.returncode == 0 and expected_stamp is not None:
        stamp_path.write_text(expected_stamp + "\n", encoding="ascii")
    return result.returncode


def load_ca_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if data.startswith(b"-----BEGIN"):
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import serialization
        except ImportError as exc:
            raise SystemExit("PEM 根证书需要 cryptography：pip install cryptography") from exc
        data = x509.load_pem_x509_certificate(data).public_bytes(serialization.Encoding.DER)
    if not data or data[0] != 0x30:
        raise SystemExit(f"{path} 不是 DER/PEM 证书")
    return data


def extract_root_ca(host: str, address: str, port: int) -> bytes:
    if not hasattr(ssl.SSLSocket, "get_verified_chain"):
        raise SystemExit("当前 Python 不支持 get_verified_chain()，请用 --ca 指定根证书")
    context = ssl.create_default_context()
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.set_ciphers(
            "ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:"
            "ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256"
        )
    except ssl.SSLError:
        pass
    try:
        with socket.create_connection((address, port), timeout=20) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                chain = tls.get_verified_chain()
    except (OSError, ssl.SSLError) as exc:
        raise SystemExit(f"预检 {host}:{port} 的 TLS 失败（{exc}）；可用 --ca 指定根证书") from exc
    if not chain:
        raise SystemExit("服务器未返回可验证证书链，请用 --ca 指定根证书")
    return bytes(chain[-1])


def split_guest_output(raw: bytes) -> tuple[list[bytes], bytes]:
    debug: list[bytes] = []
    pos = 0
    while True:
        newline = raw.find(b"\n", pos)
        if newline < 0:
            break
        line = raw[pos:newline + 1]
        if not line.startswith(b"https:"):
            break
        debug.append(line)
        pos = newline + 1
    rest = raw[pos:]
    header_end = rest.find(b"\r\n\r\n")
    if header_end >= 0:
        match = re.search(rb"(?im)^content-length:[ \t]*(\d+)[ \t]*\r?$", rest[:header_end])
        if match:
            end = header_end + 4 + int(match.group(1))
            if end <= len(rest):
                debug.extend(rest[end:].splitlines(keepends=True))
                return debug, rest[:end]
    lines = rest.splitlines(keepends=True)
    while lines and lines[-1].startswith(b"https:"):
        debug.append(lines.pop())
    return debug, b"".join(lines)


def run_public(args: argparse.Namespace) -> int:
    target = args.url if "://" in args.url else "https://" + args.url
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme.lower() != "https":
        raise SystemExit("public 模式只支持 https:// URL")
    host = parsed.hostname
    if not host:
        raise SystemExit("URL 缺少主机名")
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    if not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host):
        raise SystemExit("主机名必须是 ASCII DNS 名称")
    if not 1 <= port <= 65535:
        raise SystemExit("端口超出范围")
    if not re.fullmatch(r"/[!-~]{0,2047}", path) or "#" in path:
        raise SystemExit("请求路径必须是百分号编码的 ASCII 路径")

    bearssl = find_bearssl(args.bearssl)
    gcc = find_gcc()
    runner = find_runner()
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except OSError as exc:
        raise SystemExit(f"无法解析 {host}：{exc}") from exc
    address = infos[0][4][0]
    ca_bytes = load_ca_bytes(args.ca) if args.ca else extract_root_ca(host, address, port)

    work = ROOT / "build" / "https-public"
    work.mkdir(parents=True, exist_ok=True)
    ca_hash = hashlib.sha256(ca_bytes).hexdigest()[:12]
    ca_path = work / f"root-{ca_hash}.der"
    ca_path.write_bytes(ca_bytes)
    key = hashlib.sha256(
        f"{host}|{address}|{port}|{path}|{args.rsa_progress}|{ca_hash}|{build_stamp()}".encode()
    ).hexdigest()[:12]
    program = work / f"client-{key}.bfc"
    if args.rebuild or not program.is_file():
        build = [
            sys.executable, str(ROOT / "examples" / "build_linux_https.py"),
            str(bearssl), host, address, str(ca_path),
            "--port", str(port), "--path", path,
            "--rsa-progress", str(args.rsa_progress), "--debug-stderr", "-o", str(program),
        ]
        if subprocess.run(build, cwd=ROOT, env=child_env(gcc)).returncode != 0:
            raise SystemExit("构建失败")
    else:
        print(f"build: 复用已有产物 {program}（--rebuild 可强制重建）", flush=True)

    command = [str(runner), "--linux-syscalls"]
    if args.aot:
        command.append("--aot")
    if args.jit:
        command.append("--jit")
    if args.trace_syscalls:
        command.append("--trace-syscalls")
    command.append(str(program))
    output = args.output or (work / f"response-{key}.bin")
    log = args.log or (work / f"run-{key}.log")
    print(f"runner: {' '.join(command)}", flush=True)
    try:
        status = run_guest(command, output, log, args.timeout, runner_prefix="runner: ")
    except subprocess.TimeoutExpired as exc:
        print(f"log: {log}", flush=True)
        raise SystemExit(f"运行超过 {args.timeout:g} 秒已终止") from exc
    print(f"output: {output.stat().st_size} 字节 -> {output}", flush=True)
    print(f"log: {log}", flush=True)
    with output.open("rb") as response:
        status_line = response.readline().rstrip(b"\r\n")
    ok = status == 0 and status_line.startswith(b"HTTP/1.")
    if status_line:
        print(f"result: {status_line.decode('ascii', 'replace')}", flush=True)
    if args.print_body:
        raw = output.read_bytes()
        header_end = raw.find(b"\r\n\r\n")
        body = raw[header_end + 4:] if header_end >= 0 else raw
        sys.stdout.write(body.decode("utf-8", "replace"))
        if body and not body.endswith(b"\n"):
            sys.stdout.write("\n")
    print("result: OK" if ok else f"result: FAILED（退出码 {status}）", flush=True)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest="mode", required=True)

    local = subparsers.add_parser("local", help="配置环境后调用 run_guest_https.py")
    local.add_argument("--bearssl", type=Path, help="BearSSL 0.6 源码目录")
    local.add_argument("--cert-type", choices=CERT_TYPES, default="rsa",
                       help="本地服务器证书密钥类型（默认 rsa）")
    local.add_argument("--rsa-bits", type=int, choices=RSA_BITS_CHOICES, default=2048,
                       help="RSA 证书位数，仅 --cert-type rsa 生效（默认 2048）")

    public = subparsers.add_parser("public", help="配置环境并请求公网 HTTPS 站点")
    public.add_argument("url", help="https:// 开头的目标 URL")
    public.add_argument("--bearssl", type=Path, help="BearSSL 0.6 源码目录")
    public.add_argument("--ca", type=Path, help="DER/PEM 根证书，默认自动提取")
    public.add_argument("--rsa-progress", type=int, default=0, help="RSA 进度输出间隔（默认 0）")
    public.add_argument("--aot", action="store_true", help="启用 bfr AOT 执行")
    public.add_argument("--jit", action="store_true", help="启用 bfr JIT 执行")
    public.add_argument("--trace-syscalls", action=argparse.BooleanOptionalAction,
                        default=True, help="记录并输出 BFSC2 syscall 日志")
    public.add_argument("--rebuild", action="store_true", help="忽略缓存强制重建")
    public.add_argument("--timeout", type=float, default=7200, help="运行超时秒数（默认 7200）")
    public.add_argument("-o", "--output", type=Path, help="响应保存路径")
    public.add_argument("--log", type=Path, help="运行日志保存路径（默认 build/https-public/run-<key>.log）")
    public.add_argument("--print-body", action="store_true", help="打印响应正文")

    args, extra = parser.parse_known_args(argv)
    if args.mode == "local":
        return run_local(args, extra)
    if args.rsa_progress < 0:
        parser.error("--rsa-progress 必须是非负数")
    if args.timeout < 0:
        parser.error("--timeout 必须是非负数")
    return run_public(args)


if __name__ == "__main__":
    raise SystemExit(main())
