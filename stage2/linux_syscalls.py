"""Lower a small Linux RV32 syscall ABI to a text protocol over BF I/O."""
from contextlib import contextmanager


class LinuxSyscallsMixin:
    # These cells are outside the register file, block guard and memory service.
    SC_PTR, SC_LEFT, SC_RESULT = 61, 62, 63
    SC_CURSOR, SC_BYTE, SC_N, SC_VALID = 64, 65, 66, 67
    SC_OK, SC_MODE = 114, 119

    @contextmanager
    def sc_if(self, cell, *, eq=None, invert=False):
        e = self.e
        depth = getattr(self, "_sc_depth", 0)
        if depth >= 4:
            raise ValueError("syscall condition nesting too deep")
        flag = 115 + depth
        if eq is None:
            (e.is_zero if invert else e.is_nonzero)(flag, cell)
        else:
            e.eq_const(cell, eq, flag, e.T5)
            if invert:
                self.invert_flag(flag)
        e.loop_open(flag)
        e.zero(flag)
        self._sc_depth = depth + 1
        try:
            yield
        finally:
            self._sc_depth = depth
        e.loop_close(flag)

    def sc_char(self, ch):
        e = self.e
        e.setc(e.T0, ord(ch))
        e.out(e.T0)

    def sc_nibble_out(self, cell):
        e = self.e
        e.copy(e.T6, cell)
        e.at(0, e.T6)
        e.raw("L1#10 X1#1")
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
        e.raw("L1#10 X1#1")
        e.loop_open(e.T3)
        e.zero(e.T3)
        e.addi(e.T1, -39)
        e.loop_close(e.T3)
        e.shl(e.T0, 4)
        e.add_to(e.T0, e.T1)
        e.addi(e.T2, -1)
        e.loop_close(e.T2)
        e.copy(dst, e.T0)

    def sc_read_byte(self, check=None):
        e = self.e
        e.copy(e.MEM_ADDR, self.SC_CURSOR)
        if check:
            e.zero(self.SC_VALID)
        self._select_mapped_word(False, check=check)
        self._shift_mem_lanes((e.MEM_WORD,), False)
        e.copy(self.SC_BYTE, e.MEM_WORD)
        e.at(0, self.SC_BYTE)
        e.raw("A1#255")

    def sc_prepare_buffer(self, writable):
        e = self.e
        e.copy(self.SC_LEFT, e.reg(12))
        e.copy(e.T0, self.SC_LEFT)
        e.at(0, e.T0)
        e.raw("L1#4097 X1#1")
        with self.sc_if(e.T0):
            e.setc(self.SC_LEFT, 4096)  # Linux permits short I/O.
        e.copy(self.SC_CURSOR, self.SC_PTR)
        e.copy(self.SC_N, self.SC_LEFT)
        with self.sc_if(self.SC_PTR, invert=True):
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
            with self.sc_if(self.SC_CURSOR, invert=True):
                with self.sc_if(self.SC_N):
                    e.zero(self.SC_OK)
                    e.zero(self.SC_N)
        e.loop_close(self.SC_N)

    def sc_prepare_path(self):
        e = self.e
        e.zero(self.SC_LEFT)
        e.copy(self.SC_CURSOR, self.SC_PTR)
        e.setc(self.SC_N, 4096)
        with self.sc_if(self.SC_PTR, invert=True):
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
                e.addi(self.SC_LEFT, 1)
                e.addi(self.SC_CURSOR, 1)
                e.addi(self.SC_N, -1)
        e.loop_close(self.SC_N)
        with self.sc_if(self.SC_LEFT, eq=4096):
            e.zero(self.SC_OK)
            e.setc(self.SC_RESULT, -36)  # ENAMETOOLONG

    def gen_linux_call(self, fallthrough):
        e = self.e
        target = self.block_of(fallthrough)
        e.setc(e.MEM_RETURN, target if target is not None else len(self.blocks) + 2)
        e.setc(e.NEXT, len(self.blocks) + 3)

    def gen_linux_service_guard(self):
        e = self.e
        e.eq_const(e.NEXT, len(self.blocks) + 3, e.GUARD, e.T5)
        e.loop_open(e.GUARD)
        e.zero(e.GUARD)
        e.zero(self.SC_OK)
        e.zero(self.SC_MODE)
        e.setc(self.SC_RESULT, -38)  # ENOSYS
        e.copy(self.SC_PTR, e.reg(11))
        for nr, mode in ((56, 2), (57, 0), (63, 1), (64, 2),
                         (93, 3), (94, 3), (172, 0)):
            with self.sc_if(e.reg(17), eq=nr):
                e.setc(self.SC_OK, 1)
                e.setc(self.SC_MODE, mode)
                e.setc(self.SC_RESULT, -14)  # EFAULT during preparation
                if nr == 56:
                    self.sc_prepare_path()
                elif nr in (63, 64):
                    self.sc_prepare_buffer(writable=(nr == 63))

        with self.sc_if(self.SC_OK):
            self.sc_char(chr(30))
            for ch in "BFSC1 ":
                self.sc_char(ch)
            self.sc_hex_out(e.reg(17), 4)
            self.sc_hex_out(e.reg(10), 4)
            # Only read/write use the bounded length in the request.
            with self.sc_if(e.reg(17), eq=63):
                self.sc_hex_out(self.SC_LEFT, 4)
            with self.sc_if(e.reg(17), eq=64):
                self.sc_hex_out(self.SC_LEFT, 4)
            # Emit arg2 for calls other than read/write.
            e.copy(e.T8, e.reg(17))
            e.at(0, e.T8)
            e.raw("X1#63")
            e.loop_open(e.T8)
            e.zero(e.T8)
            e.copy(e.T7, e.reg(17))
            e.at(0, e.T7)
            e.raw("X1#64")
            e.loop_open(e.T7)
            e.zero(e.T7)
            self.sc_hex_out(e.reg(12), 4)
            e.loop_close(e.T7)
            e.loop_close(e.T8)
            self.sc_hex_out(e.reg(13), 4)
            self.sc_char(":")
            with self.sc_if(self.SC_MODE, eq=2):
                e.copy(self.SC_CURSOR, self.SC_PTR)
                e.copy(self.SC_N, self.SC_LEFT)
                e.loop_open(self.SC_N)
                self.sc_read_byte()
                self.sc_hex_out(self.SC_BYTE, 1)
                e.addi(self.SC_CURSOR, 1)
                e.addi(self.SC_N, -1)
                e.loop_close(self.SC_N)
            self.sc_char("\n")
            with self.sc_if(self.SC_MODE, eq=3):
                e.zero(e.RUN)
            with self.sc_if(self.SC_MODE, eq=3, invert=True):
                self.sc_hex_in(self.SC_RESULT, 8)
                with self.sc_if(self.SC_MODE, eq=1):
                    e.copy(self.SC_N, self.SC_RESULT)
                    e.copy(e.T0, self.SC_N)
                    e.at(0, e.T0)
                    e.raw("J1#0")
                    with self.sc_if(e.T0):
                        e.zero(self.SC_N)
                    e.copy(self.SC_CURSOR, self.SC_PTR)
                    e.loop_open(self.SC_N)
                    self.sc_hex_in(self.SC_BYTE, 2)
                    e.copy(e.MEM_ADDR, self.SC_CURSOR)
                    e.copy(e.MEM_VALUE, self.SC_BYTE)
                    e.setc(e.MEM_COUNT, 1)
                    self._gen_mem_write_service()
                    e.addi(self.SC_CURSOR, 1)
                    e.addi(self.SC_N, -1)
                    e.loop_close(self.SC_N)

        e.copy(e.reg(10), self.SC_RESULT)
        e.copy(e.NEXT, e.MEM_RETURN)
        e.eq_const(e.MEM_RETURN, len(self.blocks) + 2, e.T4, e.T5)
        e.loop_open(e.T4)
        e.zero(e.T4)
        self.halt()
        e.loop_close(e.T4)
        e.loop_close(e.GUARD)
        e.at(0, e.RUN)
