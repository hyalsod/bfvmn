"""Lower the Linux RV32 syscall ABI to the BFSC2 transport over BF I/O.

The compiler knows, per syscall, which arguments point at guest buffers.
Before a request is sent it copies input buffers into a hex payload; after the
host replies it writes any returned bytes back into guest memory through the
ordinary mapped-memory write service.  The guest never exposes its own memory
to the host.

Wire format (BFSC2):

    RS "BFSC2 " <nr><a0><a1><a2><a3><a4><a5> ":" [blob0] (":" [blob1] ...) LF

Every field is 4 little-endian bytes printed as 8 lowercase hex digits; blobs
are raw bytes printed as 2 hex digits each.  Reply:

    8 hex digits result  [ ":" hex(bytes of output blob) ]

The trailing blob is only sent when the call succeeded (result >= 0) and the
syscall returns data to a guest buffer.  BFSC1 is still understood by the
runner for backwards compatibility, but the compiler now always emits BFSC2.
"""
from contextlib import contextmanager

MASK32 = 0xFFFFFFFF

# Maximum bytes per single buffer copy; longer I/O is completed by the caller
# with a second syscall, just like a short read/write on Linux.
SC_MAX_IO = 4096
SC_MAX_PATH = 4095


class InSpec:
    """One guest -> host input blob.

    kind "path": NUL-terminated string at arg ptr_arg (max 4095 bytes).
    kind "mem": raw bytes at arg ptr_arg; length is either a constant
                ("const", n) or another argument ("arg", arg_index), capped
                at ``limit``.
    """

    def __init__(self, kind, ptr_arg, len_mode="path", len_arg=None,
                 length=None, limit=SC_MAX_IO):
        self.kind = kind
        self.ptr_arg = ptr_arg
        self.len_mode = len_mode
        self.len_arg = len_arg
        self.length = length
        self.limit = limit


def path(arg):
    return InSpec("path", arg)


def mem_arg(ptr_arg, len_arg, limit=SC_MAX_IO):
    return InSpec("mem", ptr_arg, "arg", len_arg, limit=limit)


def mem_const(ptr_arg, length):
    return InSpec("mem", ptr_arg, "const", length=length)


class OutSpec:
    """One host -> guest output blob.

    kind "fixed": always ``length`` bytes on success.
    kind "variable": ``result`` bytes on success (result >= 0).
    """

    def __init__(self, kind, ptr_arg, len_mode="const", len_arg=None,
                 length=None, limit=SC_MAX_IO, optional=False):
        self.kind = kind
        self.ptr_arg = ptr_arg
        self.len_mode = len_mode
        self.len_arg = len_arg
        self.length = length
        self.limit = limit
        self.optional = optional


def out_fixed(ptr_arg, length, optional=False):
    return OutSpec("fixed", ptr_arg, "const", length=length, optional=optional)


def out_var(ptr_arg, len_arg, limit=SC_MAX_IO):
    return OutSpec("variable", ptr_arg, "arg", len_arg, limit=limit)


def out_socket(ptr_arg, lenptr_arg, *, optional=False, data=None, option=False):
    """A socket address/option and its in/out socklen_t, optionally with data."""
    spec = OutSpec("socket", ptr_arg, "arg", lenptr_arg, optional=optional)
    spec.data = data
    spec.option = option
    return spec


def out_message(receive):
    spec = OutSpec("message", 1)
    spec.receive = receive
    return spec


def S(nr, name, inputs=(), output=None, exit=False):
    return {"nr": nr, "name": name, "inputs": list(inputs),
            "output": output, "exit": exit}


# Linux asm-generic RISC-V 32-bit syscall numbers.
LINUX_SYSCALLS = [
    # ---- file descriptors / basic I/O ----
    S(56, "openat", [path(1)]),
    S(57, "close"),
    S(63, "read", output=out_var(1, 2)),
    S(64, "write", [mem_arg(1, 2)]),
    S(62, "llseek", output=out_fixed(3, 8)),
    S(80, "fstat", output=out_fixed(1, 104)),
    S(79, "newfstatat", [path(1)], out_fixed(2, 104)),
    S(48, "faccessat", [path(1)]),
    S(439, "faccessat2", [path(1)]),
    S(17, "getcwd", output=out_var(0, 1)),
    S(49, "chdir", [path(0)]),
    S(50, "fchdir"),
    S(34, "mkdirat", [path(1)]),
    S(35, "unlinkat", [path(1)]),
    S(36, "symlinkat", [path(0), path(2)]),
    S(37, "linkat", [path(1), path(3)]),
    S(38, "renameat", [path(1), path(3)]),
    S(276, "renameat2", [path(1), path(3)]),
    S(78, "readlinkat", [path(1)], out_var(2, 3)),
    S(23, "dup"),
    S(24, "dup3"),
    S(25, "fcntl"),
    S(59, "pipe2", output=out_fixed(0, 8)),
    S(81, "sync"),
    S(82, "fsync"),
    S(83, "fdatasync"),
    S(45, "truncate", [path(0)]),
    S(46, "ftruncate"),
    S(52, "fchmod"),
    S(53, "fchmodat", [path(1)]),
    S(452, "fchmodat2", [path(1)]),
    S(55, "fchown"),
    S(54, "fchownat", [path(1)]),
    S(61, "getdents64", output=out_var(1, 2)),
    S(67, "pread64", output=out_var(1, 2)),
    S(68, "pwrite64", [mem_arg(1, 2)]),
    S(29, "ioctl"),
    S(166, "umask"),
    # ---- signals / waiting related stubs ----
    S(96, "set_tid_address"),
    S(124, "sched_yield"),
    S(93, "exit", exit=True),
    S(94, "exit_group", exit=True),
    # ---- time / random ----
    S(101, "nanosleep", [mem_const(0, 8)]),
    S(113, "clock_gettime", output=out_fixed(1, 8)),
    S(114, "clock_getres", output=out_fixed(1, 8, optional=True)),
    S(169, "gettimeofday", output=out_fixed(0, 8)),
    S(160, "uname", output=out_fixed(0, 390)),
    S(278, "getrandom", output=out_var(0, 1)),
    # ---- process identity ----
    S(172, "getpid"),
    S(173, "getppid"),
    S(174, "getuid"),
    S(175, "geteuid"),
    S(176, "getgid"),
    S(177, "getegid"),
    S(178, "gettid"),
    # ---- sockets ----
    S(198, "socket"),
    S(199, "socketpair", output=out_fixed(3, 8)),
    S(200, "bind", [mem_arg(1, 2)]),
    S(201, "listen"),
    S(202, "accept", [mem_const(2, 4)], out_socket(1, 2, optional=True)),
    S(203, "connect", [mem_arg(1, 2)]),
    S(204, "getsockname", [mem_const(2, 4)], out_socket(1, 2)),
    S(205, "getpeername", [mem_const(2, 4)], out_socket(1, 2)),
    S(206, "sendto", [mem_arg(1, 2), mem_arg(4, 5)]),
    S(207, "recvfrom", [mem_const(5, 4)],
      out_socket(4, 5, optional=True, data=(1, 2))),
    S(208, "setsockopt", [mem_arg(3, 4)]),
    S(209, "getsockopt", [mem_const(4, 4)], out_socket(3, 4, option=True)),
    S(210, "shutdown"),
    S(211, "sendmsg", output=out_message(False)),
    S(212, "recvmsg", output=out_message(True)),
    S(242, "accept4", [mem_const(2, 4)], out_socket(1, 2, optional=True)),
]


def _in_key(spec):
    return (spec.kind, spec.ptr_arg, spec.len_mode, spec.len_arg,
            spec.length, spec.limit)


def _out_key(spec):
    if spec is None:
        return None
    return (spec.kind, spec.ptr_arg, spec.len_mode, spec.len_arg,
            spec.length, spec.limit, spec.optional, getattr(spec, "data", None),
            getattr(spec, "option", False), getattr(spec, "receive", False))


def _group_syscalls():
    """Collapse syscalls with identical guest-side marshalling signatures.

    Only the buffer layout matters to generated BF code; the host still
    dispatches on the raw syscall number from the frame.
    """
    groups = {}
    order = []
    for desc in sorted(LINUX_SYSCALLS, key=lambda d: d["nr"]):
        key = (desc["exit"], tuple(_in_key(i) for i in desc["inputs"]),
               _out_key(desc["output"]))
        if key not in groups:
            groups[key] = {"inputs": desc["inputs"], "output": desc["output"],
                           "exit": desc["exit"], "members": []}
            order.append(key)
        groups[key]["members"].append(desc["nr"])
        desc["group"] = None
    for gid, key in enumerate(order):
        for nr in groups[key]["members"]:
            for desc in LINUX_SYSCALLS:
                if desc["nr"] == nr:
                    desc["group"] = gid
                    break
    return [groups[key] for key in order]


SYSCALL_GROUPS = _group_syscalls()


class LinuxSyscallsMixin:
    """Syscall transport generated once, driven by per-nr metadata cells.

    Each syscall number only fills a handful of metadata cells (input/output
    descriptor constants copied from registers); one shared engine then
    validates buffers, emits the BFSC2 frame, reads the reply, and writes
    returned bytes back through the regular guest-memory write service.  This
    keeps the expensive mapped-memory selection code to a handful of copies
    regardless of how many syscalls exist.
    """

    # Cells 64..130 are reserved for the syscall engine; cells 0..63 belong
    # to Emit (registers, temps, dispatch and memory-service state), and the
    # mapped memory image starts at MEM_CELL_BASE = 256.
    SC_PTR, SC_LEFT, SC_RESULT = 64, 65, 66
    SC_CURSOR, SC_BYTE, SC_N, SC_VALID = 67, 68, 69, 70
    SC_OK = 71
    SC_SIG = 72  # legacy, unused

    # Condition flags: 10 nesting levels, packed after the other engine cells.
    SC_FLAGS = (121, 122, 123, 124, 125, 126, 127, 128, 129, 130)

    # Per-call metadata filled by the syscall-number dispatch.
    SC_MATCH = 73      # 1 when a known syscall number matched
    IN_KIND0, IN_PTR0, IN_LEN0 = 74, 75, 76
    IN_KIND1, IN_PTR1, IN_LEN1 = 77, 78, 79
    IN_CNT = 80
    OUT_KIND, OUT_PTR, OUT_LEN, OUT_OPT = 81, 82, 83, 84
    EXIT_FLAG = 85

    # Engine scratch cells (must not be clobbered by guest-memory helpers).
    SC_IDX = 86
    CUR_PTR, CUR_LEN = 87, 88
    CUR_KIND = 89
    LOOP_N = 90
    INNER_N = 91
    REMAIN = 92
    SC_TMP = 93

    # Socket output metadata and scratch, separate from the memory service.
    SO_MODE, SO_CAP, SO_ACTUAL, SO_COUNT = 94, 95, 96, 97
    SO_DATA_PTR, SO_DATA_LEN, SO_VALUE, SO_LIMIT = 98, 99, 100, 101

    MSG_PTR, MSG_NAME, MSG_NAMELEN, MSG_IOV = 102, 103, 104, 105
    MSG_IOVCNT, MSG_CTRLLEN, MSG_WALK, MSG_LEFT = 106, 107, 108, 109
    MSG_BASE, MSG_LEN, MSG_BUDGET, MSG_TOTAL = 110, 111, 112, 113
    MSG_INDEX, MSG_TMP, MSG_CAP, MSG_ACT = 114, 115, 116, 117
    MSG_FLAGS, MSG_N, MSG_CTRL = 118, 119, 120

    # ------------------------------------------------------------------
    # condition helpers
    # ------------------------------------------------------------------
    def _sc_flag(self):
        depth = getattr(self, "_sc_depth", 0)
        if depth >= len(self.SC_FLAGS):
            raise ValueError("syscall condition nesting too deep")
        return self.SC_FLAGS[depth], depth

    @contextmanager
    def sc_if(self, cell, *, eq=None, invert=False):
        e = self.e
        flag, depth = self._sc_flag()
        if eq is None:
            (e.is_zero if invert else e.is_nonzero)(flag, cell)
        else:
            e.eq_const(cell, eq, flag, e.T5)
            if invert:
                self.invert_flag(flag)
        e.flag_open(flag)
        e.zero(flag)
        self._sc_depth = depth + 1
        try:
            yield
        finally:
            self._sc_depth = depth
        e.flag_close(flag)

    @contextmanager
    def sc_lt(self, cell, k, *, invert=False):
        """Branch on unsigned (cell < k), optionally inverted (cell >= k)."""
        e = self.e
        flag, depth = self._sc_flag()
        e.copy(flag, cell)
        e.at(0, flag)
        e.raw(f"L1#0x{k & MASK32:08x}")
        if invert:
            self.invert_flag(flag)
        e.flag_open(flag)
        e.zero(flag)
        self._sc_depth = depth + 1
        try:
            yield
        finally:
            self._sc_depth = depth
        e.flag_close(flag)

    # ------------------------------------------------------------------
    # low-level character / hex helpers
    # ------------------------------------------------------------------
    def sc_char(self, ch):
        e = self.e
        e.setc(e.T0, ord(ch))
        e.out(e.T0)

    def sc_nibble_out(self, cell):
        e = self.e
        e.copy(e.T6, cell)
        e.at(0, e.T6)
        e.raw("L1#10 X1#0x00000001")
        e.loop_open(e.T6)
        e.zero(e.T6)
        e.addi(cell, 39)
        e.loop_close(e.T6)
        e.addi(cell, 48)
        e.out(cell)

    def sc_hex_out(self, cell, size):
        """Emit size little-endian bytes as lowercase hexadecimal."""
        e = self.e
        e.copy(e.T0, cell)
        e.setc(e.T2, size)
        e.loop_open(e.T2)
        e.copy(e.T1, e.T0)
        e.at(0, e.T1)
        e.raw("A1#255")
        e.copy(e.T3, e.T1)
        e.shr(e.T3, 4)
        self.sc_nibble_out(e.T3)
        e.at(0, e.T1)
        e.raw("A1#15")
        self.sc_nibble_out(e.T1)
        e.shr(e.T0, 8)
        e.addi(e.T2, -1)
        e.loop_close(e.T2)

    def sc_hex_in(self, dst, digits):
        """Read big-endian hexadecimal digits from the BF input channel."""
        e = self.e
        e.zero(e.T0)
        e.setc(e.T2, digits)
        e.loop_open(e.T2)
        e.inp(e.T1)
        e.addi(e.T1, -48)
        e.copy(e.T3, e.T1)
        e.at(0, e.T3)
        e.raw("L1#10 X1#0x00000001")
        e.loop_open(e.T3)
        e.zero(e.T3)
        e.addi(e.T1, -39)
        e.loop_close(e.T3)
        e.shl(e.T0, 4)
        e.add_to(e.T0, e.T1)
        e.addi(e.T2, -1)
        e.loop_close(e.T2)
        e.copy(dst, e.T0)

    # ------------------------------------------------------------------
    # guest memory access helpers
    # ------------------------------------------------------------------
    def sc_read_byte(self, check=None):
        """SC_BYTE = guest byte at SC_CURSOR; optional SC_VALID check."""
        e = self.e
        e.copy(e.MEM_ADDR, self.SC_CURSOR)
        if check:
            e.zero(self.SC_VALID)
        self._select_mapped_word(False, check=check, syscall_data=True)
        self._shift_mem_lanes(e.MEM_WORD)
        e.copy(self.SC_BYTE, e.MEM_WORD)
        e.at(0, self.SC_BYTE)
        e.raw("A1#255")

    def sc_write_byte(self):
        """Write SC_BYTE to guest memory at SC_CURSOR (validated earlier)."""
        e = self.e
        e.copy(e.MEM_ADDR, self.SC_CURSOR)
        e.copy(e.MEM_VALUE, self.SC_BYTE)
        self._gen_mem_write_part(byte_only=True)

    def _sc_cap_cell(self, cell, limit):
        e = self.e
        e.copy(e.T0, cell)
        e.at(0, e.T0)
        e.raw(f"L1#{limit + 1} X1#0x00000001")
        with self.sc_if(e.T0):
            e.setc(cell, limit)

    def sc_validate_mem(self, ptr, length, writable):
        """Validate [ptr, ptr+length) is mapped; on failure SC_OK=0."""
        e = self.e
        e.copy(self.SC_CURSOR, ptr)
        e.copy(self.SC_N, length)
        with self.sc_if(ptr, invert=True):
            with self.sc_if(self.SC_N):
                e.zero(self.SC_OK)
                e.zero(self.SC_N)
        e.loop_open(self.SC_N)
        self.sc_read_byte("write" if writable else "read")
        with self.sc_if(self.SC_VALID, invert=True):
            e.zero(self.SC_OK)
            e.zero(self.SC_N)
        with self.sc_if(self.SC_VALID):
            e.addi(self.SC_CURSOR, 1)
            e.addi(self.SC_N, -1)
        e.loop_close(self.SC_N)

    def sc_prepare_path(self, ptr_cell, len_cell):
        """Scan a NUL-terminated path into len_cell; validate readability."""
        e = self.e
        e.zero(len_cell)
        e.copy(self.SC_CURSOR, ptr_cell)
        e.setc(self.SC_N, SC_MAX_PATH + 1)
        with self.sc_if(ptr_cell, invert=True):
            e.zero(self.SC_OK)
            e.zero(self.SC_N)
        e.loop_open(self.SC_N)
        self.sc_read_byte("read")
        with self.sc_if(self.SC_VALID, invert=True):
            e.zero(self.SC_OK)
            e.zero(self.SC_N)
        with self.sc_if(self.SC_VALID):
            with self.sc_if(self.SC_BYTE, invert=True):
                e.zero(self.SC_N)
            with self.sc_if(self.SC_BYTE):
                e.addi(len_cell, 1)
                e.addi(self.SC_CURSOR, 1)
                e.addi(self.SC_N, -1)
        e.loop_close(self.SC_N)
        with self.sc_if(len_cell, eq=SC_MAX_PATH + 1):
            e.zero(self.SC_OK)
            e.setc(self.SC_RESULT, -36)  # ENAMETOOLONG

    # ------------------------------------------------------------------
    # shared engine
    # ------------------------------------------------------------------
    def _sc_select_input(self):
        """CUR_{KIND,PTR,LEN} = slot[SC_IDX]."""
        e = self.e
        with self.sc_if(self.SC_IDX, eq=0):
            e.copy(self.CUR_KIND, self.IN_KIND0)
            e.copy(self.CUR_PTR, self.IN_PTR0)
            e.copy(self.CUR_LEN, self.IN_LEN0)
        with self.sc_if(self.SC_IDX):
            e.copy(self.CUR_KIND, self.IN_KIND1)
            e.copy(self.CUR_PTR, self.IN_PTR1)
            e.copy(self.CUR_LEN, self.IN_LEN1)

    def _sc_store_len(self):
        e = self.e
        with self.sc_if(self.SC_IDX, eq=0):
            e.copy(self.IN_LEN0, self.CUR_LEN)
        with self.sc_if(self.SC_IDX):
            e.copy(self.IN_LEN1, self.CUR_LEN)

    def _sc_min(self, dst, a, b):
        """Unsigned minimum of two cells."""
        e = self.e
        e.copy(dst, a)
        e.copy(e.T4, a)
        e.at(0, e.T4)
        e.raw(f"t1@{b}")
        with self.sc_if(e.T4, invert=True):
            e.copy(dst, b)

    def _sc_socket_prepare(self):
        """Read the guest socklen_t and check the writable output ranges."""
        e = self.e
        e.zero(self.SO_CAP)
        with self.sc_if(self.OUT_PTR, invert=True):
            with self.sc_if(self.OUT_OPT):
                e.zero(self.IN_CNT)  # accept/recvfrom without an address
            with self.sc_if(self.OUT_OPT, invert=True):
                e.zero(self.SC_OK)
        with self.sc_if(self.OUT_PTR):
            with self.sc_if(self.OUT_LEN, invert=True):
                e.zero(self.SC_OK)
            with self.sc_if(self.OUT_LEN):
                # Read four bytes backwards, checking that the length is writable.
                e.copy(self.SC_CURSOR, self.OUT_LEN)
                e.addi(self.SC_CURSOR, 3)
                e.setc(self.SC_N, 4)
                e.loop_open(self.SC_N)
                self.sc_read_byte("write")
                with self.sc_if(self.SC_VALID, invert=True):
                    e.zero(self.SC_OK)
                    e.zero(self.SC_N)
                with self.sc_if(self.SC_VALID):
                    e.shl(self.SO_CAP, 8)
                    e.add_to(self.SO_CAP, self.SC_BYTE)
                    e.addi(self.SC_CURSOR, -1)
                    e.addi(self.SC_N, -1)
                e.loop_close(self.SC_N)
                with self.sc_if(self.SO_MODE, eq=3):
                    self._sc_cap_cell(self.SO_CAP, SC_MAX_IO)
                with self.sc_if(self.SO_MODE, invert=True):
                    self._sc_cap_cell(self.SO_CAP, 128)
                self.sc_validate_mem(self.OUT_PTR, self.SO_CAP, True)
        with self.sc_if(self.SO_MODE, eq=2):
            self._sc_cap_cell(self.SO_DATA_LEN, SC_MAX_IO)
            self.sc_validate_mem(self.SO_DATA_PTR, self.SO_DATA_LEN, True)

    def _sc_socket_receive(self):
        """Decode length, address/option bytes, then optional recvfrom data."""
        e = self.e
        e.copy(self.SC_TMP, self.SC_RESULT)
        e.at(0, self.SC_TMP)
        e.raw("J1#0")  # 1 for a negative result
        with self.sc_if(self.SC_TMP, invert=True):
            e.inp(e.T1)  # ':'
            e.zero(self.SO_ACTUAL)
            for shift in (0, 8, 16, 24):
                self.sc_hex_in(self.SO_VALUE, 2)
                if shift:
                    e.shl(self.SO_VALUE, shift)
                e.add_to(self.SO_ACTUAL, self.SO_VALUE)
            self._sc_min(self.SO_COUNT, self.SO_CAP, self.SO_ACTUAL)
            e.copy(self.SC_CURSOR, self.OUT_PTR)
            e.loop_open(self.SO_COUNT)
            self.sc_hex_in(self.SC_BYTE, 2)
            self.sc_write_byte()
            e.addi(self.SC_CURSOR, 1)
            e.addi(self.SO_COUNT, -1)
            e.loop_close(self.SO_COUNT)
            with self.sc_if(self.OUT_PTR):
                e.copy(self.SC_CURSOR, self.OUT_LEN)
                e.copy(self.SO_VALUE, self.SO_ACTUAL)
                for _ in range(4):
                    e.copy(self.SC_BYTE, self.SO_VALUE)
                    e.at(0, self.SC_BYTE)
                    e.raw("A1#255")
                    self.sc_write_byte()
                    e.addi(self.SC_CURSOR, 1)
                    e.shr(self.SO_VALUE, 8)
            with self.sc_if(self.SO_MODE, eq=2):
                self._sc_min(self.SO_COUNT, self.SC_RESULT, self.SO_DATA_LEN)
                e.copy(self.SC_CURSOR, self.SO_DATA_PTR)
                e.loop_open(self.SO_COUNT)
                self.sc_hex_in(self.SC_BYTE, 2)
                self.sc_write_byte()
                e.addi(self.SC_CURSOR, 1)
                e.addi(self.SO_COUNT, -1)
                e.loop_close(self.SO_COUNT)

    def _sc_read_u32(self, ptr, dst):
        """Read a little endian guest word, checking each byte."""
        e = self.e
        e.copy(self.SC_CURSOR, ptr)
        e.addi(self.SC_CURSOR, 3)
        e.setc(self.SC_N, 4)
        e.zero(dst)
        e.loop_open(self.SC_N)
        self.sc_read_byte("read")
        with self.sc_if(self.SC_VALID, invert=True):
            e.zero(self.SC_OK)
            e.zero(self.SC_N)
        with self.sc_if(self.SC_VALID):
            e.shl(dst, 8)
            e.add_to(dst, self.SC_BYTE)
            e.addi(self.SC_CURSOR, -1)
            e.addi(self.SC_N, -1)
        e.loop_close(self.SC_N)

    def _sc_wire_u32(self, dst):
        e = self.e
        e.zero(dst)
        for shift in (0, 8, 16, 24):
            self.sc_hex_in(self.SO_VALUE, 2)
            if shift:
                e.shl(self.SO_VALUE, shift)
            e.add_to(dst, self.SO_VALUE)

    def _sc_store_u32(self, ptr, value):
        e = self.e
        e.copy(self.SC_CURSOR, ptr)
        e.copy(self.SO_VALUE, value)
        for _ in range(4):
            e.copy(self.SC_BYTE, self.SO_VALUE)
            e.at(0, self.SC_BYTE)
            e.raw("A1#255")
            self.sc_write_byte()
            e.addi(self.SC_CURSOR, 1)
            e.shr(self.SO_VALUE, 8)

    def _sc_msg_iovs(self, action):
        """Walk RV32 iovecs; at most 16 entries and 4096 bytes per call."""
        e = self.e
        e.copy(self.MSG_WALK, self.MSG_IOV)
        e.copy(self.MSG_LEFT, self.MSG_IOVCNT)
        if action == "receive":
            self._sc_min(self.MSG_BUDGET, self.SC_RESULT, self.MSG_TOTAL)
        else:
            e.setc(self.MSG_BUDGET, SC_MAX_IO)
        if action == "validate":
            e.zero(self.MSG_TOTAL)
        e.loop_open(self.MSG_LEFT)
        self._sc_read_u32(self.MSG_WALK, self.MSG_BASE)
        e.addi(self.MSG_WALK, 4)
        self._sc_read_u32(self.MSG_WALK, self.MSG_LEN)
        e.addi(self.MSG_WALK, 4)
        self._sc_min(self.SO_COUNT, self.MSG_LEN, self.MSG_BUDGET)
        e.sub_from(self.MSG_BUDGET, self.SO_COUNT)
        if action == "validate":
            e.add_to(self.MSG_TOTAL, self.SO_COUNT)
            with self.sc_if(self.SO_MODE, eq=5):
                self.sc_validate_mem(self.MSG_BASE, self.SO_COUNT, True)
            with self.sc_if(self.SO_MODE, eq=4):
                self.sc_validate_mem(self.MSG_BASE, self.SO_COUNT, False)
        else:
            e.copy(self.SC_CURSOR, self.MSG_BASE)
            e.loop_open(self.SO_COUNT)
            if action == "send":
                self.sc_read_byte()
                self.sc_hex_out(self.SC_BYTE, 1)
            else:
                self.sc_hex_in(self.SC_BYTE, 2)
                self.sc_write_byte()
            e.addi(self.SC_CURSOR, 1)
            e.addi(self.SO_COUNT, -1)
            e.loop_close(self.SO_COUNT)
        e.addi(self.MSG_LEFT, -1)
        e.loop_close(self.MSG_LEFT)

    def _sc_msg_engine(self):
        """Flatten msghdr/iovec for BFSC2 and scatter received data back."""
        e = self.e
        e.copy(self.MSG_PTR, self.OUT_PTR)
        with self.sc_if(self.MSG_PTR, invert=True):
            e.zero(self.SC_OK)
        with self.sc_if(self.SO_MODE, eq=5):
            e.setc(self.MSG_N, 28)
            self.sc_validate_mem(self.MSG_PTR, self.MSG_N, True)
        e.copy(self.MSG_WALK, self.MSG_PTR)
        e.zero(self.MSG_INDEX)
        e.setc(self.MSG_LEFT, 7)
        e.loop_open(self.MSG_LEFT)
        self._sc_read_u32(self.MSG_WALK, self.MSG_TMP)
        for index, dst in enumerate((self.MSG_NAME, self.MSG_NAMELEN, self.MSG_IOV,
                                     self.MSG_IOVCNT, self.MSG_CTRL, self.MSG_CTRLLEN)):
            with self.sc_if(self.MSG_INDEX, eq=index):
                e.copy(dst, self.MSG_TMP)
        e.addi(self.MSG_WALK, 4)
        e.addi(self.MSG_INDEX, 1)
        e.addi(self.MSG_LEFT, -1)
        e.loop_close(self.MSG_LEFT)
        with self.sc_lt(self.MSG_IOVCNT, 17, invert=True):
            e.zero(self.SC_OK)
            e.setc(self.SC_RESULT, -22)
            e.zero(self.MSG_IOVCNT)
        with self.sc_if(self.SO_MODE, eq=4):
            with self.sc_if(self.MSG_CTRLLEN):
                e.zero(self.SC_OK)
                e.setc(self.SC_RESULT, -95)  # ancillary data is not transported
            with self.sc_lt(self.MSG_NAMELEN, 129, invert=True):
                e.zero(self.SC_OK)
                e.setc(self.SC_RESULT, -22)
        e.copy(self.MSG_CAP, self.MSG_NAMELEN)
        self._sc_cap_cell(self.MSG_CAP, 128)
        with self.sc_if(self.MSG_NAME, invert=True):
            e.zero(self.MSG_CAP)
        with self.sc_if(self.SO_MODE, eq=4):
            self.sc_validate_mem(self.MSG_NAME, self.MSG_CAP, False)
        with self.sc_if(self.SO_MODE, eq=5):
            self.sc_validate_mem(self.MSG_NAME, self.MSG_CAP, True)
        self._sc_msg_iovs("validate")
        with self.sc_if(self.SC_OK):
            self.sc_char("\x1e")
            for ch in "BFSC2 ":
                self.sc_char(ch)
            self.sc_hex_out(e.reg(17), 4)
            self.sc_hex_out(e.reg(10), 4)  # fd
            self.sc_hex_out(self.MSG_PTR, 4)
            self.sc_hex_out(e.reg(12), 4)  # flags
            self.sc_hex_out(self.MSG_TOTAL, 4)
            self.sc_hex_out(self.MSG_CAP, 4)
            e.is_nonzero(self.SO_VALUE, self.MSG_NAME)
            self.sc_hex_out(self.SO_VALUE, 4)
            self.sc_char(":")
            with self.sc_if(self.SO_MODE, eq=4):
                e.copy(self.SC_CURSOR, self.MSG_NAME)
                e.copy(self.SO_COUNT, self.MSG_CAP)
                e.loop_open(self.SO_COUNT)
                self.sc_read_byte()
                self.sc_hex_out(self.SC_BYTE, 1)
                e.addi(self.SC_CURSOR, 1)
                e.addi(self.SO_COUNT, -1)
                e.loop_close(self.SO_COUNT)
                self.sc_char(":")
                self._sc_msg_iovs("send")
            self.sc_char("\n")
            self.sc_hex_in(self.SC_RESULT, 8)
            e.copy(self.SC_TMP, self.SC_RESULT)
            e.at(0, self.SC_TMP)
            e.raw("J1#0")
            with self.sc_if(self.SC_TMP, invert=True):
                with self.sc_if(self.SO_MODE, eq=5):
                    e.inp(e.T1)  # ':'
                    self._sc_wire_u32(self.MSG_ACT)
                    self._sc_wire_u32(self.MSG_FLAGS)
                    self._sc_min(self.SO_COUNT, self.MSG_CAP, self.MSG_ACT)
                    e.copy(self.SC_CURSOR, self.MSG_NAME)
                    e.loop_open(self.SO_COUNT)
                    self.sc_hex_in(self.SC_BYTE, 2)
                    self.sc_write_byte()
                    e.addi(self.SC_CURSOR, 1)
                    e.addi(self.SO_COUNT, -1)
                    e.loop_close(self.SO_COUNT)
                    e.copy(self.MSG_WALK, self.MSG_PTR)
                    e.addi(self.MSG_WALK, 4)
                    self._sc_store_u32(self.MSG_WALK, self.MSG_ACT)
                    e.addi(self.MSG_WALK, 16)
                    e.zero(self.MSG_TMP)
                    self._sc_store_u32(self.MSG_WALK, self.MSG_TMP)
                    e.addi(self.MSG_WALK, 4)
                    self._sc_store_u32(self.MSG_WALK, self.MSG_FLAGS)
                    self._sc_msg_iovs("receive")

    def sc_engine(self):
        e = self.e
        with self.sc_if(self.SO_MODE):
            self._sc_socket_prepare()
        # ---- Phase 1: scan paths and validate input memory blocks ----
        # A single checked byte-read loop serves both NUL-terminated paths
        # (kind 1, limit 4096, stop at NUL) and fixed memory blocks (kind 2,
        # length from metadata, capped at 4096).  CUR_LEN counts valid bytes.
        e.zero(self.SC_IDX)
        e.copy(self.LOOP_N, self.IN_CNT)
        e.loop_open(self.LOOP_N)
        self._sc_select_input()
        with self.sc_if(self.CUR_KIND, eq=2):
            self._sc_cap_cell(self.CUR_LEN, 4096)
            e.copy(self.REMAIN, self.CUR_LEN)
            e.zero(self.CUR_LEN)
        with self.sc_if(self.CUR_KIND, eq=1):
            e.setc(self.REMAIN, 4096)
            e.zero(self.CUR_LEN)
        with self.sc_if(self.CUR_PTR, invert=True):
            with self.sc_if(self.REMAIN):
                e.zero(self.SC_OK)
                e.zero(self.REMAIN)
        e.copy(self.SC_CURSOR, self.CUR_PTR)
        e.loop_open(self.REMAIN)
        self.sc_read_byte("read")
        with self.sc_if(self.SC_VALID, invert=True):
            e.zero(self.SC_OK)
            e.zero(self.REMAIN)
        with self.sc_if(self.SC_VALID):
            with self.sc_if(self.CUR_KIND, eq=1):
                with self.sc_if(self.SC_BYTE, invert=True):
                    e.zero(self.REMAIN)
                with self.sc_if(self.SC_BYTE):
                    e.addi(self.CUR_LEN, 1)
                    e.addi(self.SC_CURSOR, 1)
                    e.addi(self.REMAIN, -1)
            with self.sc_if(self.CUR_KIND, eq=2):
                e.addi(self.CUR_LEN, 1)
                e.addi(self.SC_CURSOR, 1)
                e.addi(self.REMAIN, -1)
        e.loop_close(self.REMAIN)
        with self.sc_if(self.CUR_KIND, eq=1):
            with self.sc_if(self.CUR_LEN, eq=4096):
                e.zero(self.SC_OK)
                e.setc(self.SC_RESULT, -36)  # ENAMETOOLONG
        self._sc_store_len()
        e.addi(self.SC_IDX, 1)
        e.addi(self.LOOP_N, -1)
        e.loop_close(self.LOOP_N)

        with self.sc_if(self.OUT_KIND):
            self._sc_cap_cell(self.OUT_LEN, 4096)
            with self.sc_if(self.OUT_OPT):
                with self.sc_if(self.OUT_PTR):
                    self.sc_validate_mem(self.OUT_PTR, self.OUT_LEN, True)
            with self.sc_if(self.OUT_OPT, invert=True):
                self.sc_validate_mem(self.OUT_PTR, self.OUT_LEN, True)

        # ---- Phase 2: emit frame, read reply ----
        with self.sc_if(self.SC_OK):
            self.sc_char("\x1e")
            for ch in "BFSC2 ":
                self.sc_char(ch)
            self.sc_hex_out(e.reg(17), 4)
            for i in range(6):
                self.sc_hex_out(e.reg(10 + i), 4)
            self.sc_char(":")
            e.zero(self.SC_IDX)
            e.copy(self.LOOP_N, self.IN_CNT)
            e.loop_open(self.LOOP_N)
            with self.sc_if(self.SC_IDX):
                self.sc_char(":")
            self._sc_select_input()
            e.copy(self.SC_CURSOR, self.CUR_PTR)
            e.copy(self.INNER_N, self.CUR_LEN)
            e.loop_open(self.INNER_N)
            self.sc_read_byte()
            self.sc_hex_out(self.SC_BYTE, 1)
            e.addi(self.SC_CURSOR, 1)
            e.addi(self.INNER_N, -1)
            e.loop_close(self.INNER_N)
            e.addi(self.SC_IDX, 1)
            e.addi(self.LOOP_N, -1)
            e.loop_close(self.LOOP_N)
            self.sc_char("\n")

            with self.sc_if(self.EXIT_FLAG):
                e.zero(e.RUN)
            with self.sc_if(self.EXIT_FLAG, invert=True):
                self.sc_hex_in(self.SC_RESULT, 8)
                with self.sc_if(self.SO_MODE):
                    self._sc_socket_receive()
                with self.sc_if(self.OUT_KIND):
                    e.copy(self.SC_TMP, self.SC_RESULT)
                    e.at(0, self.SC_TMP)
                    e.raw("J1#0")
                    with self.sc_if(self.OUT_OPT):
                        with self.sc_if(self.OUT_PTR, invert=True):
                            e.setc(self.SC_TMP, 1)
                    with self.sc_if(self.SC_TMP, invert=True):
                        e.inp(e.T1)  # consume ':'
                        with self.sc_if(self.OUT_KIND, eq=2):
                            e.copy(self.INNER_N, self.SC_RESULT)
                        with self.sc_if(self.OUT_KIND, eq=1):
                            e.copy(self.INNER_N, self.OUT_LEN)
                        e.copy(self.SC_CURSOR, self.OUT_PTR)
                        e.loop_open(self.INNER_N)
                        self.sc_hex_in(self.SC_BYTE, 2)
                        self.sc_write_byte()
                        e.addi(self.SC_CURSOR, 1)
                        e.addi(self.INNER_N, -1)
                        e.loop_close(self.INNER_N)

    def _sc_emit_meta(self, desc):
        e = self.e
        e.setc(self.SC_MATCH, 1)
        e.setc(self.EXIT_FLAG, 1 if desc["exit"] else 0)
        inputs = desc["inputs"]
        e.setc(self.IN_CNT, len(inputs))
        slots = ((self.IN_KIND0, self.IN_PTR0, self.IN_LEN0),
                 (self.IN_KIND1, self.IN_PTR1, self.IN_LEN1))
        for idx, spec in enumerate(inputs):
            kind_cell, ptr_cell, len_cell = slots[idx]
            e.setc(kind_cell, 1 if spec.kind == "path" else 2)
            e.copy(ptr_cell, e.reg(10 + spec.ptr_arg))
            if spec.kind == "path":
                e.zero(len_cell)
            elif spec.len_mode == "arg":
                e.copy(len_cell, e.reg(10 + spec.len_arg))
            else:
                e.setc(len_cell, spec.length)
        out = desc["output"]
        if out is None:
            e.setc(self.OUT_KIND, 0)
        elif out.kind == "socket":
            e.setc(self.OUT_KIND, 0)
            e.setc(self.SO_MODE, 3 if out.option else 2 if out.data else 1)
            e.copy(self.OUT_PTR, e.reg(10 + out.ptr_arg))
            e.copy(self.OUT_LEN, e.reg(10 + out.len_arg))
            e.setc(self.OUT_OPT, 1 if out.optional else 0)
            if out.data:
                e.copy(self.SO_DATA_PTR, e.reg(10 + out.data[0]))
                e.copy(self.SO_DATA_LEN, e.reg(10 + out.data[1]))
        elif out.kind == "message":
            e.setc(self.OUT_KIND, 0)
            e.setc(self.SO_MODE, 5 if out.receive else 4)
            e.copy(self.OUT_PTR, e.reg(10 + out.ptr_arg))
        else:
            e.setc(self.OUT_KIND, 2 if out.kind == "variable" else 1)
            e.copy(self.OUT_PTR, e.reg(10 + out.ptr_arg))
            if out.len_mode == "arg":
                e.copy(self.OUT_LEN, e.reg(10 + out.len_arg))
            else:
                e.setc(self.OUT_LEN, out.length)
            e.setc(self.OUT_OPT, 1 if out.optional else 0)

    # ------------------------------------------------------------------
    # integration points used by RV32Compiler
    # ------------------------------------------------------------------
    def gen_linux_call(self, fallthrough):
        e = self.e
        target = fallthrough if self.block_of(fallthrough) is not None else e.SERVICE_END
        e.setc(e.MEM_RETURN, target)
        e.setc(e.NEXT, e.SERVICE_LINUX)

    def gen_linux_service_guard(self, syscall_numbers):
        e = self.e
        # Every dispatch visits this guard. Equality produces a single bit,
        # so testing the low byte avoids a four-lane nonzero reduction.
        e.eq_const(e.NEXT, e.SERVICE_LINUX, e.GUARD, e.T5)
        e.flag_open(e.GUARD)
        e.zero(e.GUARD)
        e.zero(self.SC_OK)
        e.setc(self.SC_RESULT, -38)  # ENOSYS
        e.zero(self.SC_MATCH)
        e.setc(self.IN_CNT, 0)
        e.setc(self.OUT_KIND, 0)
        e.zero(self.SO_MODE)
        e.setc(self.EXIT_FLAG, 0)
        descs = sorted((d for d in LINUX_SYSCALLS
                        if syscall_numbers is None or d["nr"] in syscall_numbers),
                       key=lambda d: d["nr"])
        has_messages = any(d["output"] is not None and d["output"].kind == "message"
                           for d in descs)

        def emit_nr_range(lo, hi):
            if hi - lo == 1:
                d = descs[lo]
                with self.sc_if(e.reg(17), eq=d["nr"]):
                    self._sc_emit_meta(d)
                return
            mid = (lo + hi) // 2
            pivot = descs[mid]["nr"]
            with self.sc_lt(e.reg(17), pivot):
                emit_nr_range(lo, mid)
            with self.sc_lt(e.reg(17), pivot, invert=True):
                emit_nr_range(mid, hi)

        if descs:
            emit_nr_range(0, len(descs))

        with self.sc_if(self.SC_MATCH):
            e.setc(self.SC_OK, 1)
            e.setc(self.SC_RESULT, -14)  # EFAULT during preparation
            if has_messages:
                with self.sc_lt(self.SO_MODE, 4):
                    self.sc_engine()
                with self.sc_lt(self.SO_MODE, 4, invert=True):
                    self._sc_msg_engine()
            else:
                self.sc_engine()

        e.copy(e.reg(10), self.SC_RESULT)
        e.copy(e.NEXT, e.MEM_RETURN)
        e.eq_const(e.MEM_RETURN, e.SERVICE_END, e.T4, e.T5)
        e.flag_open(e.T4)
        e.zero(e.T4)
        self.halt()
        e.flag_close(e.T4)
        e.flag_close(e.GUARD)
        e.at(0, e.RUN)
