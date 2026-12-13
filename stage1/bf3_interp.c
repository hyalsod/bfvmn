/* stage1/bf3_interp.c — 高速「三磁带 32 位」Brainfuck 变体解释器
 *
 * ============================ 方言 ============================
 * （见 stage1/README 与 AI_prompt.txt）
 *   - 三条彼此独立的磁带 (1/2/3)，每条各有自己的数据指针，初始指向 0
 *   - 单元为 32 位无符号整数，按模 2^32 环绕
 *   - 指令 = 操作符 + 磁带编号，例如 +1  -2  >3  <1  [2  ]2  .1  ,1
 *   - <N 在当前指针已是 0 时 → 运行期错误（规范里的「未定义/崩溃」）
 *   - .N 输出当前单元的最低字节；,N 读一字节写入最低字节并清高 24 位
 *   - 其它字符一律视为注释；'#' 到行尾也是注释
 *
 * ============================ 两种执行后端 ============================
 *   1) 解释器（--interp）：逐条派发，语义最直白，作为 JIT 的对照基准。
 *   2) JIT（默认，仅 x86-64 Windows）：把折叠后的指令序列译成
 *      x86-64 机器码，放进 VirtualAlloc 出来的可执行内存直接跑。
 *
 * 为什么需要 JIT —— 以及它的实测收益
 * ----------------------------------
 * 每一层 polyfill（stage1 的 transpiler）都会把一条三磁带指令展开成
 * 约 3.5 KB 标准 BF，于是哪怕很小的 C 程序，在三磁带层也是
 * 「几千万到几千亿步」的规模。
 *
 * 【实测结论，如实记录】JIT 相对解释器只有约 **1.7 倍** 提升
 * （a5_rec：320 Msteps/s → 545 Msteps/s），远低于最初预期的十几倍。
 * 原因是解释器本来就不慢：解析期已把指令折叠成「带计数的单条指令」，
 * 一次派发要干几十个字节的活，switch 的分支预测命中率极高，
 * 每次派发实际只要 3~5 个周期。JIT 省掉的正是这几拍。
 *
 * 换句话说：**这里的瓶颈不是派发开销，而是步数本身。**
 * 真正值得优化的是 vm_to_bf 的条件跳转展开 —— 实测 b5_switch
 * （4 次循环的小 switch）产生 1460 亿步，JIT 也要跑 63 秒。
 *
 * JIT 省掉的东西：
 *   - 三条磁带的**当前指针偏移常驻寄存器**（r12/r13/r14），
 *     一条 >N / <N 退化成一条 add；
 *   - 一个单元访问就是一条带 SIB 寻址的 mov/inc/add；
 *   - 循环条件就是 cmp + je/jne，配对目标在发射期填成机器码偏移；
 *   - putchar/getchar 走寄存器里的函数指针，一条 call reg。
 *
 * ============================ 语义细节 ============================
 * '#' 是**行注释**，不是普通非指令字符。
 * 早期版本把 '#' 当成与空白一样逐字跳过，但 stage_vm/vm_to_bf 生成的
 * 注释里含有 `# ---- 块 0：指令 0..10 ----`，其中的 `0..1` 恰好匹配
 * 「.数字」= 输出指令，于是解释器凭空多输出 \x00 / \x01 ——
 * 实测 `Hello` 变成 `\x01Hello`、`AB` 变成 `\x00A\x00B`。
 * 正确语义：'#' 到行尾整段都不参与指令解析。
 *
 * ============================ 折叠规则 ============================
 * 只折叠**严格紧邻**的同类 ±/>/<（同磁带），遇到 '[' ']' '.' ',' 或
 * 任何其它字节立即停止。早期版本探测下一条时只看类别与磁带是否相同，
 * 于是 `.1 [1 -1 ]1 .1` 里的两个 `.1` 被合并，中间整个清零循环被吞掉，
 * 输出流里凭空多出 \0（实测 `AB` → `\0\0A\0B\0`）。
 *
 * 另外折叠 `[t -t ]t` 与 `[t +t ]t` 为「单元清零」：
 * 二者最终都把单元变成 0（[+] 靠 2^32 环绕），直接置零是等价且 O(1) 的。
 *
 * ============================ 构建与运行 ============================
 * gcc -std=c99 -O2 -o bf3_interp stage1/bf3_interp.c
 *   ./bf3_interp program.bf [input_file]        # JIT（默认）
 *   ./bf3_interp --interp program.bf            # 解释器（对照）
 *   ./bf3_interp --count program.bf             # JIT + 指令计数
 */

#define _POSIX_C_SOURCE 200809L

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#include <windows.h>
/* Windows 上必须切二进制模式，否则 0x0A 会被写成 0D 0A，污染被测输出 */
static void stdout_binary(void)
{
    _setmode(_fileno(stdout), _O_BINARY);
}
#else
static void stdout_binary(void) {}
#endif

/* ------------------------------------------------------------------ *
 * 磁带尺寸
 *
 * JIT 需要「编译期已知」的上界才能把越界检查压成一条 cmp，因此不再
 * 动态倍增，而是直接按上限保留：每条磁带 4M 个 32 位单元（16 MB）。
 * 内存用 VirtualAlloc / calloc 取得，页是**懒提交**的 —— 只用到前
 * 几万个单元时，实际驻留内存只有几十 KB。
 *
 * 本项目最大地址是 VM_MEM_WORDS = 65536 字，4M 有 64 倍余量。
 * ------------------------------------------------------------------ */
#define TAPE_CELLS  (4u << 20)              /* 每条磁带的单元数 */
#define TAPE_BYTES  (TAPE_CELLS * 4u)       /* 每条磁带的字节数 */
#define N_TAPES     3
#define CTR_DISP    ((int32_t)(N_TAPES * TAPE_BYTES))  /* 计数器在块尾 */

typedef enum {
    I_ADD,   /* 当前单元 += arg (mod 2^32) */
    I_MOVE,  /* 指针 += arg（单元数） */
    I_OUT,
    I_IN,
    I_JZ,    /* 单元为 0 → 跳到 match+1 */
    I_JNZ,   /* 单元非 0 → 跳到 match+1 */
    I_CLEAR  /* 单元清零 */
} Kind;

typedef struct {
    Kind      k;
    int       tape;   /* 0,1,2 对应磁带 1,2,3 */
    long long arg;
    size_t    match;
} Op;

static Op    *ops;
static size_t nops, cap_ops;

/* 三条磁带共处一块连续内存，各自只记「带内字节偏移」。
 * 共享一个基址的好处是 JIT 只需要一个基址寄存器。 */
static uint32_t *tape_block;
static unsigned  tape_off[N_TAPES];
static unsigned long long steps;

static unsigned char *input_buf;
static size_t         input_len, input_pos;

static int g_no_fold_clear = 0;

static void die(const char *msg)
{
    fflush(stdout);
    fprintf(stderr, "bf3_interp: %s\n", msg);
    exit(2);
}

static void *xrealloc(void *p, size_t n)
{
    void *q = realloc(p, n);
    if (!q) die("out of memory");
    return q;
}

static size_t push_op(Kind k, int tape, long long arg)
{
    if (nops == cap_ops) {
        cap_ops = cap_ops ? cap_ops * 2 : 1024;
        ops = xrealloc(ops, cap_ops * sizeof *ops);
    }
    ops[nops].k     = k;
    ops[nops].tape  = tape;
    ops[nops].arg   = arg;
    ops[nops].match = 0;
    return nops++;
}

/* 从 src[i] 起尝试解析一条带磁带编号的指令；成功返回 1 并推进 i */
static int parse_instr(const unsigned char *src, size_t len, size_t *ip, Kind *k, int *tape)
{
    size_t i = *ip;
    if (i >= len) return 0;
    unsigned char c = src[i];
    Kind kind;
    switch (c) {
    case '+': kind = I_ADD;  break;
    case '-': kind = I_ADD;  break;
    case '>': kind = I_MOVE; break;
    case '<': kind = I_MOVE; break;
    case '.': kind = I_OUT;  break;
    case ',': kind = I_IN;   break;
    case '[': kind = I_JZ;   break;
    case ']': kind = I_JNZ;  break;
    default: return 0;
    }
    if (i + 1 >= len) return 0;
    unsigned char d = src[i + 1];
    if (d < '1' || d > '3') return 0; /* 不是三磁带指令，当作注释 */
    *k    = kind;
    *tape = d - '1';
    *ip   = i + 2;
    return 1;
}

/* 探测 src[i..] 是否恰好是 `-t]t` 或 `+t]t`（用于折叠成清单元） */
static int probe_clear(const unsigned char *src, size_t len, size_t i, int t)
{
    if (i + 3 >= len) return 0;
    if (src[i] != '-' && src[i] != '+') return 0;
    if (src[i + 1] != (unsigned char)('1' + t)) return 0;
    if (src[i + 2] != ']') return 0;
    if (src[i + 3] != (unsigned char)('1' + t)) return 0;
    return 1;
}

static void compile_program(const unsigned char *src, size_t len)
{
    size_t *brstack[N_TAPES];
    size_t  brn[N_TAPES];
    size_t  i = 0;

    memset(brstack, 0, sizeof brstack);
    memset(brn, 0, sizeof brn);

    while (i < len) {
        if (src[i] == '#') {
            while (i < len && src[i] != '\n') ++i;
            continue;
        }

        Kind k;
        int  t;
        if (!parse_instr(src, len, &i, &k, &t)) { ++i; continue; }

        /* ---- 折叠连续的同类 ±/>/<（严格紧邻、同磁带）---- */
        if (k == I_ADD || k == I_MOVE) {
            int step_sign = (src[i - 2] == '-' || src[i - 2] == '<') ? -1 : 1;
            long long total = step_sign;
            size_t    j     = i;

            while (j + 1 < len) {
                unsigned char c = src[j];
                unsigned char d = src[j + 1];
                int same = 0;
                if (k == I_ADD) {
                    same = (c == '+' || c == '-');
                } else {
                    same = (c == '>' || c == '<');
                }
                if (!same) break;
                if (d != (unsigned char)('1' + t)) break;
                total += (c == '-' || c == '<') ? -1 : 1;
                j += 2;
            }
            i = j;

            if (k == I_ADD) {
                const long long MOD = 4294967296LL;
                total %= MOD;
                if (total == 0) continue;
                push_op(I_ADD, t, total);
            } else {
                if (total == 0) continue;
                push_op(I_MOVE, t, total);
            }
            continue;
        }

        /* 输出/输入：逐条保留，绝不折叠（有副作用的动作，合并极易出错） */
        if (k == I_OUT || k == I_IN) {
            push_op(k, t, 1);
            continue;
        }

        if (k == I_JZ) {
            /* `[t -t ]t` / `[t +t ]t` 等价于「单元 = 0」，直接折叠。
             * 注意这里只是**生成 I_CLEAR**，不改变括号配对语义。 */
            if (!g_no_fold_clear && probe_clear(src, len, i, t)) {
                i += 4;
                push_op(I_CLEAR, t, 0);
                continue;
            }
            brstack[t] = xrealloc(brstack[t], (brn[t] + 1) * sizeof *brstack[t]);
            brstack[t][brn[t]++] = push_op(I_JZ, t, 0);
            continue;
        }
        /* I_JNZ */
        if (brn[t] == 0) die("unmatched ']' (tape mismatch or extra close)");
        size_t open  = brstack[t][--brn[t]];
        size_t close = push_op(I_JNZ, t, 0);
        ops[open].match  = close;
        ops[close].match = open;
    }

    for (int t = 0; t < N_TAPES; ++t) {
        if (brn[t] != 0) die("unmatched '['");
        free(brstack[t]);
    }
}

static int read_input_byte(void)
{
    if (input_buf) {
        if (input_pos >= input_len) return -1;
        return input_buf[input_pos++];
    }
    return getchar();
}

/* ================================================================== *
 *  后端 1：解释器（对照基准）
 * ================================================================== */

static unsigned long long g_max_steps;   /* 0 = 不限 */

static int run_interp(void)
{
    size_t ip = 0;
    uint32_t *cells[N_TAPES];
    for (int t = 0; t < N_TAPES; ++t) cells[t] = tape_block + (size_t)t * TAPE_CELLS;

    while (ip < nops) {
        Op *op = &ops[ip];
        uint32_t *c = cells[op->tape] + tape_off[op->tape];
        ++steps;

        if (g_max_steps && steps > g_max_steps) {
            fflush(stdout);
            fprintf(stderr, "bf3_interp: 达到步数上限 %llu\n", g_max_steps);
            return 3;
        }

        switch (op->k) {
        case I_ADD:
            *c = (uint32_t)(*c + (uint64_t)op->arg);
            ++ip;
            break;
        case I_MOVE: {
            long long d  = op->arg;
            long long np = (long long)tape_off[op->tape] + d;
            if (np < 0 || np >= (long long)TAPE_CELLS) {
                fflush(stdout);
                fprintf(stderr,
                        "bf3_interp: tape %d 指针越界：偏移 %u，移动 %lld（指令 #%zu）\n",
                        op->tape + 1, tape_off[op->tape], d, ip);
                die("pointer moved outside tape");
            }
            tape_off[op->tape] = (unsigned)np;
            ++ip;
            break;
        }
        case I_OUT:
            for (long long n = 0; n < op->arg; ++n) putchar((int)(*c & 0xFF));
            ++ip;
            break;
        case I_IN:
            for (long long n = 0; n < op->arg; ++n) {
                int ch = read_input_byte();
                *c = (uint32_t)(ch < 0 ? 0 : (ch & 0xFF));
            }
            ++ip;
            break;
        case I_CLEAR:
            *c = 0;
            ++ip;
            break;
        case I_JZ:
            ip = (*c == 0) ? op->match + 1 : ip + 1;
            break;
        case I_JNZ:
            ip = (*c != 0) ? op->match + 1 : ip + 1;
            break;
        default:
            die("internal: bad opcode");
        }
    }
    return 0;
}

/* ================================================================== *
 *  后端 2：x86-64 JIT
 *
 *  寄存器分配（全部是 callee-saved，跨 putchar/getchar 调用保持）
 *    r15 = 三条磁带共享的基址
 *    r12 = 磁带 1 的带内字节偏移
 *    r13 = 磁带 2 的带内字节偏移
 *    r14 = 磁带 3 的带内字节偏移
 *    rbx = putchar 的地址
 *    rbp = read_input_byte 的地址
 *
 *  于是（带偏移 tape*TAPE_BYTES 作为 disp32）：
 *    +N        → inc/add dword [r15 + rX + disp], imm32
 *    >N / <N   → add rXd, 字节数 ; cmp rXd, TAPE_BYTES ; jae 失败桩
 *    [N / ]N   → cmp dword [..], 0 ; je/jne 到**机器码偏移**
 *    .N        → mov 参数寄存器, [..] ; and 0xFF ; call rbx
 *    ,N        → call rbp ; 负值(EOF)归零 ; mov [..], eax
 *
 *  越界检查合并成一条：偏移是 32 位无符号，左移越界会环绕成巨大的数，
 *  与右移越界一样被 `jae` 抓到，不必分两个方向判。
 *
 *  寻址形式固定为 [r15 + rX*1 + disp32]：
 *    modrm = 0x84 | (reg<<3)   (mod=10，rm=100 表示后跟 SIB)
 *    sib   = (rX<<3) | 0x07    (index=rX，base=r15，scale=1)
 *    REX   = 0x40 | 0x02(X) | 0x01(B) = 0x43（reg 字段 <8 时无需 REX.R）
 *  index 字段 100 在 REX.X=0 时表示「无 index」，而 r12 的编码恰好也是
 *  100 —— 这正是必须把 REX.X 置 1 的原因，也是第一版 JIT 崩溃的根因。
 * ================================================================== */

#if defined(_WIN32) && (defined(__x86_64__) || defined(_M_X64))
#define HAVE_JIT 1
#else
#define HAVE_JIT 0
#endif

#if HAVE_JIT

/* Windows x64 下整型参数在 rcx/rdx；Linux 的 SysV 是 rdi/rsi。
 * 这里只实现 Windows x64（本项目的开发与验证环境）。 */
#define ARG0 1   /* ecx */
#define ARG1 2   /* edx */

typedef struct {
    uint8_t *buf;
    size_t   len, cap;
} CodeBuf;

static void e8(CodeBuf *c, uint8_t v)
{
    if (c->len == c->cap) {
        c->cap = c->cap ? c->cap * 2 : 65536;
        c->buf = xrealloc(c->buf, c->cap);
    }
    c->buf[c->len++] = v;
}

static void e32(CodeBuf *c, int32_t v)
{
    for (int i = 0; i < 4; ++i) e8(c, (uint8_t)((uint32_t)v >> (8 * i)));
}

static void e64(CodeBuf *c, uint64_t v)
{
    for (int i = 0; i < 8; ++i) e8(c, (uint8_t)(v >> (8 * i)));
}

/* mov r64, imm64 */
static void e_movabs(CodeBuf *c, int reg, uint64_t v)
{
    e8(c, (uint8_t)(0x48 | ((reg >= 8) ? 0x01 : 0x00)));
    e8(c, (uint8_t)(0xB8 + (reg & 7)));
    e64(c, v);
}

/* [r15 + rX*1 + disp32] 的 modrm/sib/disp。reg_field 必须 < 8。 */
static void e_mem(CodeBuf *c, uint8_t reg_field, int tape, int32_t disp)
{
    e8(c, (uint8_t)(0x84 | ((reg_field & 7) << 3)));      /* mod=10 rm=100 */
    e8(c, (uint8_t)(((4 + tape) << 3) | 0x07));           /* index=rX base=r15 */
    e32(c, disp);
}

#define REX_MEM 0x43   /* W=0 R=0 X=1 B=1 */

static int32_t tape_disp(int tape) { return (int32_t)tape * (int32_t)TAPE_BYTES; }

/* +N / -N */
static void emit_add_cell(CodeBuf *c, int tape, long long v)
{
    int32_t disp = tape_disp(tape);
    if (v == 1) {
        e8(c, REX_MEM); e8(c, 0xFF); e_mem(c, 0, tape, disp);        /* inc dword */
    } else if (v == -1) {
        e8(c, REX_MEM); e8(c, 0xFF); e_mem(c, 1, tape, disp);        /* dec dword */
    } else {
        e8(c, REX_MEM); e8(c, 0x81); e_mem(c, 0, tape, disp);        /* add dword,imm32 */
        e32(c, (int32_t)v);
    }
}

/* >N / <N：偏移是 32 位无符号，环绕后由后面的 jae 统一抓越界 */
static void emit_move(CodeBuf *c, int tape, long long delta)
{
    e8(c, 0x41); e8(c, 0x81);                                     /* add rXd, imm32 */
    e8(c, (uint8_t)(0xC0 | (4 + tape)));
    e32(c, (int32_t)(delta * 4));
}

/* cmp rXd, TAPE_BYTES ; jae <失败桩>。目标偏移发射期留空，稍后回填。 */
static size_t emit_bounds_check(CodeBuf *c, int tape, size_t *fix_at)
{
    e8(c, 0x41); e8(c, 0x81);                                     /* cmp rXd, imm32 */
    e8(c, (uint8_t)(0xF8 | (4 + tape)));
    e32(c, (int32_t)TAPE_BYTES);
    e8(c, 0x0F); e8(c, 0x83);                                     /* jae rel32 */
    *fix_at = c->len;
    e32(c, 0);
    return c->len;
}

static void emit_out(CodeBuf *c, int tape)
{
    e8(c, REX_MEM); e8(c, 0x8B); e_mem(c, ARG0, tape, tape_disp(tape)); /* mov ecx,[..] */
    e8(c, 0x81); e8(c, (uint8_t)(0xE0 | ARG0)); e32(c, 0xFF);           /* and ecx,0xFF */
    e8(c, 0xFF); e8(c, 0xD3);                                           /* call rbx */
}

static void emit_in(CodeBuf *c, int tape)
{
    e8(c, 0xFF); e8(c, 0xD5);                                     /* call rbp -> eax */
    /* EOF 是负值 → 存 0；否则存低 8 位。无分支实现： */
    e8(c, 0x89); e8(c, 0xC1);                                     /* mov ecx, eax */
    e8(c, 0xC1); e8(c, 0xF9); e8(c, 0x1F);                        /* sar ecx, 31 */
    e8(c, 0xF7); e8(c, 0xD1);                                     /* not ecx     */
    e8(c, 0x21); e8(c, 0xC8);                                     /* and eax, ecx */
    e8(c, 0x25); e32(c, 0xFF);                                    /* and eax, 0xFF */
    e8(c, REX_MEM); e8(c, 0x89); e_mem(c, 0, tape, tape_disp(tape)); /* mov [..],eax */
}

static void emit_cmp_zero(CodeBuf *c, int tape)
{
    e8(c, REX_MEM); e8(c, 0x83); e_mem(c, 7, tape, tape_disp(tape));
    e8(c, 0x00);                                                  /* cmp dword [..], 0 */
}

static void emit_clear(CodeBuf *c, int tape)
{
    e8(c, REX_MEM); e8(c, 0xC7); e_mem(c, 0, tape, tape_disp(tape));
    e32(c, 0);                                                    /* mov dword [..], 0 */
}

/* inc qword [r15 + CTR_DISP] —— 计数器放在磁带块之后，
 * 只用 callee-saved 的 r15 寻址，跨 putchar/getchar 调用无需重载。 */
static void emit_step_inc(CodeBuf *c)
{
    e8(c, 0x49); e8(c, 0xFF);      /* REX.W+B, FF /0 */
    e8(c, 0x87);                   /* mod=10, reg=000, rm=111 → [r15+disp32] */
    e32(c, CTR_DISP);
}

static void tape_fail(int tape, unsigned off)
{
    fflush(stdout);
    fprintf(stderr, "bf3_interp: tape %d 指针越界：偏移 %u（上限 %u 字节）\n",
            tape + 1, off, TAPE_BYTES);
    die("pointer moved outside tape");
}

static void *alloc_exec(size_t n)
{
    return VirtualAlloc(NULL, n, MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE);
}

static void free_exec(void *p) { VirtualFree(p, 0, MEM_RELEASE); }

typedef struct { size_t at; size_t target; } Fixup;

static int run_jit(int count_steps)
{
    CodeBuf  c;
    size_t  *code_off;
    Fixup   *fix;      size_t nfix = 0, capfix = 0;
    size_t   fail_at[N_TAPES];

    memset(&c, 0, sizeof c);
    code_off = xrealloc(NULL, (nops + 1) * sizeof *code_off);
    fix      = NULL;

    /* ---------------- 序言 ---------------- */
    /* push rbp / rbx / r12 / r13 / r14 / r15 ; sub rsp, 0x28
     * 进入时 rsp ≡ 8 (mod 16)，6 次 push 后仍 ≡ 8，再减 40 → ≡ 0，
     * 满足 Windows x64 对 call 前 16 字节对齐 + 32 字节影子空间的要求。 */
    static const uint8_t pro[] = {
        0x55, 0x53,
        0x41, 0x54, 0x41, 0x55, 0x41, 0x56, 0x41, 0x57,
        0x48, 0x83, 0xEC, 0x28,
    };
    for (size_t i = 0; i < sizeof pro; ++i) e8(&c, pro[i]);

    e_movabs(&c, 15, (uint64_t)(uintptr_t)tape_block);   /* r15 = 磁带基址 */
    e_movabs(&c, 3,  (uint64_t)(uintptr_t)&putchar);     /* rbx = putchar  */
    e_movabs(&c, 5,  (uint64_t)(uintptr_t)&read_input_byte); /* rbp = 读一字节 */

    e8(&c, 0x45); e8(&c, 0x31); e8(&c, 0xE4);            /* xor r12d, r12d */
    e8(&c, 0x45); e8(&c, 0x31); e8(&c, 0xED);            /* xor r13d, r13d */
    e8(&c, 0x45); e8(&c, 0x31); e8(&c, 0xF6);            /* xor r14d, r14d */

    /* ---------------- 指令展开 ---------------- */
    for (size_t i = 0; i < nops; ++i) {
        Op *op = &ops[i];
        code_off[i] = c.len;
        if (count_steps) emit_step_inc(&c);

        switch (op->k) {
        case I_ADD:   emit_add_cell(&c, op->tape, op->arg); break;
        case I_MOVE: {
            emit_move(&c, op->tape, op->arg);
            size_t at;
            emit_bounds_check(&c, op->tape, &at);
            if (nfix == capfix) {
                capfix = capfix ? capfix * 2 : 1024;
                fix = xrealloc(fix, capfix * sizeof *fix);
            }
            /* target 暂记为「第 tape 个失败桩」，等桩位置确定后再算 */
            fix[nfix].at = at;
            fix[nfix].target = (size_t)-1 - (size_t)op->tape;
            ++nfix;
            break;
        }
        case I_CLEAR: emit_clear(&c, op->tape); break;
        case I_OUT:   emit_out(&c, op->tape); break;
        case I_IN:    emit_in(&c, op->tape); break;
        case I_JZ:
            emit_cmp_zero(&c, op->tape);
            e8(&c, 0x0F); e8(&c, 0x84);                  /* je rel32 */
            if (nfix == capfix) {
                capfix = capfix ? capfix * 2 : 1024;
                fix = xrealloc(fix, capfix * sizeof *fix);
            }
            fix[nfix].at = c.len;
            fix[nfix].target = op->match + 1;
            ++nfix;
            e32(&c, 0);
            break;
        case I_JNZ:
            emit_cmp_zero(&c, op->tape);
            e8(&c, 0x0F); e8(&c, 0x85);                  /* jne rel32 */
            if (nfix == capfix) {
                capfix = capfix ? capfix * 2 : 1024;
                fix = xrealloc(fix, capfix * sizeof *fix);
            }
            fix[nfix].at = c.len;
            fix[nfix].target = op->match + 1;
            ++nfix;
            e32(&c, 0);
            break;
        default:
            die("internal: bad opcode in jit");
        }
    }
    code_off[nops] = c.len;

    /* ---------------- 收尾：把偏移写回全局，然后恢复寄存器返回 -------- */
    e_movabs(&c, 0, (uint64_t)(uintptr_t)&tape_off[0]); e8(&c, 0x44); e8(&c, 0x89); e8(&c, 0xE0); /* [rax]=r12d */
    e_movabs(&c, 0, (uint64_t)(uintptr_t)&tape_off[1]); e8(&c, 0x44); e8(&c, 0x89); e8(&c, 0xE8); /* [rax]=r13d */
    e_movabs(&c, 0, (uint64_t)(uintptr_t)&tape_off[2]); e8(&c, 0x44); e8(&c, 0x89); e8(&c, 0xF0); /* [rax]=r14d */

    static const uint8_t epi[] = {
        0x48, 0x83, 0xC4, 0x28,
        0x41, 0x5F, 0x41, 0x5E, 0x41, 0x5D, 0x41, 0x5C,
        0x5B, 0x5D, 0xC3,
    };
    for (size_t i = 0; i < sizeof epi; ++i) e8(&c, epi[i]);

    /* ---------------- 三个越界失败桩（冷路径）---------------- */
    for (int t = 0; t < N_TAPES; ++t) {
        fail_at[t] = c.len;
        e_movabs(&c, 0, (uint64_t)(uintptr_t)&tape_fail);   /* mov rax, fail */
        e8(&c, 0xB9); e32(&c, t);                           /* mov ecx, t    */
        e8(&c, 0x44); e8(&c, 0x89);                         /* mov edx, rXd  */
        e8(&c, (uint8_t)(0xD0 | (4 + t)));
        e8(&c, 0xFF); e8(&c, 0xD0);                         /* call rax      */
        e8(&c, 0x0F); e8(&c, 0x0B);                         /* ud2（不应到达）*/
    }

    /* ---------------- 回填跳转 ---------------- */
    for (size_t i = 0; i < nfix; ++i) {
        size_t at = fix[i].at;
        size_t tgt;
        if (fix[i].target > (size_t)-1 - N_TAPES) {
            tgt = fail_at[(size_t)-1 - fix[i].target];
        } else {
            tgt = code_off[fix[i].target];
        }
        int32_t rel = (int32_t)((long long)tgt - ((long long)at + 4));
        c.buf[at + 0] = (uint8_t)((uint32_t)rel);
        c.buf[at + 1] = (uint8_t)((uint32_t)rel >> 8);
        c.buf[at + 2] = (uint8_t)((uint32_t)rel >> 16);
        c.buf[at + 3] = (uint8_t)((uint32_t)rel >> 24);
    }

    /* ---------------- 落到可执行内存并运行 ---------------- */
    void *code = alloc_exec(c.len ? c.len : 1);
    if (!code) die("JIT: 无法分配可执行内存（VirtualAlloc 失败）");
    memcpy(code, c.buf, c.len);

    typedef void (*JitFn)(void);
    ((JitFn)code)();

    if (count_steps) {
        /* 计数器放在三条磁带之后 */
        steps = *(unsigned long long *)((uint8_t *)tape_block + CTR_DISP);
    }

    free_exec(code);
    free(c.buf);
    free(code_off);
    free(fix);
    return 0;
}

#endif /* HAVE_JIT */

/* ================================================================== */

static void *alloc_tapes(void)
{
#ifdef _WIN32
    /* MEM_COMMIT 的页由内核置零，且**首次触碰才真正占用物理内存** */
    void *p = VirtualAlloc(NULL, (size_t)N_TAPES * TAPE_BYTES + 64,
                           MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!p) die("out of memory (VirtualAlloc)");
    return p;
#else
    void *p = calloc((size_t)N_TAPES * TAPE_CELLS + 16, sizeof(uint32_t));
    if (!p) die("out of memory");
    return p;
#endif
}

int main(int argc, char **argv)
{
    int use_interp = 0;
    int count_steps = 0;
    int ai = 1;

    for (; ai < argc; ++ai) {
        if (strcmp(argv[ai], "--interp") == 0)           use_interp = 1;
        else if (strcmp(argv[ai], "--no-jit") == 0)      use_interp = 1;
        else if (strcmp(argv[ai], "--count") == 0)       count_steps = 1;
        else if (strcmp(argv[ai], "--no-fold-clear") == 0) g_no_fold_clear = 1;
        else if (strcmp(argv[ai], "--max-steps") == 0 && ai + 1 < argc)
            g_max_steps = strtoull(argv[++ai], NULL, 0);
        else break;
    }

    if (argc - ai < 1) {
        fprintf(stderr,
                "usage: %s [--interp] [--count] [--max-steps N] <program.bf> [input_file]\n",
                argv[0]);
        return 2;
    }

    stdout_binary();

    const char *prog_path  = argv[ai];
    const char *input_path = (argc - ai >= 2) ? argv[ai + 1] : NULL;

    FILE *fp = fopen(prog_path, "rb");
    if (!fp) { perror(prog_path); return 2; }
    if (fseek(fp, 0, SEEK_END) != 0) { perror("fseek"); return 2; }
    long sz = ftell(fp);
    if (sz < 0) { perror("ftell"); return 2; }
    rewind(fp);
    unsigned char *src = xrealloc(NULL, (size_t)sz + 1);
    if (sz > 0 && fread(src, 1, (size_t)sz, fp) != (size_t)sz) die("short read");
    fclose(fp);

    compile_program(src, (size_t)sz);
    free(src);

    if (input_path) {
        FILE *ipf = fopen(input_path, "rb");
        if (!ipf) { perror(input_path); return 2; }
        if (fseek(ipf, 0, SEEK_END) != 0) { perror("fseek"); return 2; }
        long n = ftell(ipf);
        rewind(ipf);
        input_len = (n > 0) ? (size_t)n : 0;
        input_buf = xrealloc(NULL, input_len + 1);
        if (input_len && fread(input_buf, 1, input_len, ipf) != input_len) die("short input read");
        fclose(ipf);
    }

    tape_block = alloc_tapes();
    memset(tape_off, 0, sizeof tape_off);
    steps = 0;

#if HAVE_JIT
    if (!use_interp) {
        run_jit(count_steps);
        fflush(stdout);
        fprintf(stderr, "[bf3_interp] mode=jit ops=%zu steps=%llu ptr=(%u,%u,%u)\n",
                nops, steps, tape_off[0], tape_off[1], tape_off[2]);
        return 0;
    }
#endif

    int rc = run_interp();
    fflush(stdout);
    fprintf(stderr, "[bf3_interp] mode=interp ops=%zu steps=%llu ptr=(%u,%u,%u)\n",
            nops, steps, tape_off[0], tape_off[1], tape_off[2]);
    return rc;
}
