p="stage3/rv32i_to_s1.py"
s=open(p,encoding="utf-8").read()
# mem_addr_const 只支持 rs1==2(sp)。扩展为支持 s0(x8)：
#   s0 = sp + K（K 是编译期常量，由 addi s0,sp,K 设置）
s=s.replace('''        d = decode(self.words[addrs[idx_in_block]])
        if d["kind"] not in ("load", "store"):
            return None
        if d["rs1"] != 2:
            return None                      # 只用 sp 相对访问
        return (sp + d["imm"]) & MASK32''',
'''        d = decode(self.words[addrs[idx_in_block]])
        if d["kind"] not in ("load", "store"):
            return None
        base_reg = d["rs1"]
        if base_reg == 2:
            base = sp
        elif base_reg == 8:
            # s0 在 gcc 的帧指针模式下等于 sp + 帧大小（`addi s0,sp,K`）。
            # 这里在块内追踪 `addi s0,sp,K` 的 K。
            base = self._blk_reg_offset(addrs, idx_in_block, sp, 8)
            if base is None:
                return None
        else:
            return None
        return (base + d["imm"]) & MASK32

    def _blk_reg_offset(self, addrs: list[int], idx: int, sp: int,
                        reg: int) -> int | None:
        """块内追踪 `addi x[reg], sp, K`，返回该寄存器在 idx 处的常量值。

        只在「寄存器由 sp 加常量定义」时成立；若被其它方式写过就返回 None
        （保守退化到展开式间接寻址，保证正确性）。
        """
        val: int | None = None
        for j in range(idx):
            d = decode(self.words[addrs[j]])
            if d["kind"] != "imm":
                continue
            if d["rd"] == reg and d["rs1"] == 2 and d["f3"] == 0:
                val = (sp + d["imm"]) & MASK32
            elif d["rd"] == reg:
                val = None                    # 被其它指令写过：作废
        return val''')
open(p,"w",encoding="utf-8").write(s)
print("extended mem_addr_const to support s0 base")
