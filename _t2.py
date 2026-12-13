import sys, json
sys.path.insert(0,"tools"); sys.path.insert(0,"stage3")
from rv32i_to_s1 import RV32Compiler, decode
img=open("build/arr.bin","rb").read()
m=json.loads(open("build/arr.json",encoding="utf-8").read())
c=RV32Compiler(img, m["symbols"], m["symbols"]["main_"]["addr"])
# 检查 gen_store 展开路径的临时格使用
# _addr_parts 用 T0,T1,T2
# 然后 eq_const(wi, k, cond, scr) 用 T4,T5，但 wi=T1
# 关键：_addr_parts 之后 gen_store 里 e.copy(val, e.reg(rs2)) 用 T7
#   然后 for k: eq_const(wi=T1, ...) —— T1 还在用，OK
# 但 if_assign 用 T4,T5 作 scratch，而 eq_const 的 out 也是 T4！
#   eq_const(wi, k, T4, T5) -> T4 = 结果
#   if_assign(ram.cell(k), val, T4, T5) -> copy(T5, T4); loop(T5)
#   这里 T5 是 scratch，但 eq_const 内部也用 T5？看代码
import inspect
print(inspect.getsource(RV32Compiler.if_assign))
