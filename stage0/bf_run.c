/* ============================================================================
 * stage0/bf_run.c — 标准 Brainfuck（stage0）高速解释器   [C99]
 * ============================================================================
 *
 * 本文件是 C → RV32I → stage1（三磁带 32 位 BF）→ stage0（标准 BF）这条
 * 编译链最底层的「唯一真实执行层」。上层生成的 BF 程序动辄几百 MB 文本、
 * 几十亿步，所以这里同时追求三件事：
 *
 *   1) 语义**完全标准**（任何合法 BF 程序的行为都符合通行定义）；
 *   2) 加载 / 解析 / 执行都尽量快（折叠 + 跳转表 + 紧循环）；
 *   3) **步数精确且与优化无关**：同一个程序的步数不因是否折叠而改变，
 *      这样才能拿它当「代码生成器的性能尺子」。
 *
 * ----------------------------------------------------------------------------
 * 一、语义（标准 BF）
 * ----------------------------------------------------------------------------
 *   - 数据：无符号 8 位单元，`+` / `-` 按模 256 环绕；
 *   - 磁带：向左右两侧均可增长、**零初始化**，初始指针在地址 0；
 *   - `.`：把当前单元字节原样写到 stdout（Windows 下强制二进制模式）；
 *   - `,`：从 stdin 读一个字节；**遇到 EOF 写入 0，且此后每次读都写 0**；
 *   - `[` `]`：当前单元为 0 则跳到匹配的 `]` 之后 / 非 0 则跳回匹配的 `[`
 *     **之后**。为什么跳回到 `[` 之后而不是 `[` 本身：`]` 刚刚验证过单元非 0，
 *     所以 `[` 若被重新求值也一定不会跳走，两者**语义完全等价**；跳过这次
 *     多余的求值既省一次派发（循环回边是 BF 最热的路径），又让步数口径与
 *     经典朴素解释器（`if (cell) pc = match[pc]; pc++`）逐条对齐；
 *   - 其余所有字符（含空白、换行、注释）一律忽略，且不打断折叠；
 *   - 指针下溢（地址 < 0）：**默认报错**（退出码 1）；加 --allow-negative
 *     后允许向左增长（磁带本来就是双向可增长的）。
 *
 * ----------------------------------------------------------------------------
 * 二、步数（step）定义 —— 这是本工具最关键的一条约定
 * ----------------------------------------------------------------------------
 *   **一步 = 一条被执行的指令字符（+ - > < . , [ ]）贡献的 1 个计数单位。**
 *
 *   解释器内部会把连续相同的 + - > < 折叠成「带计数的操作」以提速，
 *   但步数**永远按原始指令字符数累加**：
 *       `>>>`            折叠成 1 个操作，执行一次记 3 步；
 *       `+++++`          折叠成 1 个操作，执行一次记 5 步；
 *       `++--`           不互相抵消，折叠成 2 个操作（+2、-2），记 4 步；
 *       `+ 注释 +`       折叠成 1 个操作（注释不打断 run），记 2 步；
 *       `.` `,` `[` `]`  每次求值各记 1 步。
 *
 *   由此得到两条重要性质（测试里逐条验证）：
 *     (a) **--no-fold 与折叠模式的步数逐位相同**，只有速度不同；
 *     (b) **本解释器的步数 == 一个逐字符执行的朴素解释器所执行的指令字符
 *         总数**。循环回边记在 `]` 名下（1 步），跳过的 `[` 不再计步，
 *         这与 `while (pc < n) { switch (...) { case ']': if (c) pc = match[pc]; } pc++; }`
 *         这种经典实现完全一致。
 *   换言之，步数是「程序的工作量」，不是「解释器的派发次数」。
 *   派发次数（folded op 执行次数）作为统计量单独报告。
 *
 *   --max-steps 的判定粒度是「操作」：一个折叠操作（例如 `+` × 1000）整体
 *   计入步数后再与该上限比较。因此中止瞬间可能已经越过上限，但**报告的
 *   步数会被夹紧到恰好等于上限**——否则同一程序在折叠 / 非折叠两种模式下
 *   会报出相差一个折叠计数的步数（实测 tic_tac_toe.bf: 80000002 vs
 *   80000001），「步数与优化无关」这条约定就破了。夹紧同时也符合朴素语义：
 *   朴素解释器执行满 N 步后，是在准备执行第 N+1 步时才被叫停的。
 *
 * ----------------------------------------------------------------------------
 * 三、性能设计
 * ----------------------------------------------------------------------------
 *   1) 程序文件：整块载入内存。≥ 1 MiB 的文件优先 mmap（Windows:
 *      CreateFileMapping / MapViewOfFile），失败再退回流式 fread；
 *      解析完成后立刻释放（几百 MB 的映射不会和运行时内存抢地方）。
 *   2) 解析两遍（为了「精确分配、无 realloc 峰值」）：
 *        第 1 遍：统计指令数、折叠后操作数、括号深度并**校验括号配对**；
 *        第 2 遍：发射折叠后的操作数组，同时填好跳转表。
 *      非指令字符在第 1 遍就被跳过，后续所有逻辑都针对紧凑的指令流。
 *   3) 折叠相同的相邻 + - > < 和短搬运循环（`--no-fold` 可关闭）。
 *      `+` 与 `-` 不互相抵消，`>` 与 `<` 不互相抵消 —— 因为抵消会让
 *      「折叠后步数 == 未折叠步数」失效（见第二节）。
 *   4) 操作数组是 8 字节定长结构（int32 载荷 + 1 字节操作码），
 *      热循环里 `switch` 一个稠密的小枚举，GCC 会编译成跳转表；
 *      热循环全程用局部变量维护 mem / cap / off，不碰函数指针、不碰结构体。
 *   5) 磁带用 calloc 几何增长；**扩容只拷贝真正被触及的区间**
 *      （区间外的字节一定是 0，拷贝它们纯属浪费）。
 *   6) 输出使用 64 KiB 缓冲。输入通过 fgetc 按需读取，支持交互式单行输入。
 *
 * ----------------------------------------------------------------------------
 * 四、退出码
 * ----------------------------------------------------------------------------
 *   0  正常结束
 *   1  运行期/IO/内存错误（含磁带下溢、磁带超过 --max-tape、分配失败）
 *   2  程序解析错误（括号不配对），错误信息给出字节偏移与指令序号
 *   3  超过 --max-steps
 *
 * ----------------------------------------------------------------------------
 * 五、已知限制
 * ----------------------------------------------------------------------------
 *   - 折叠操作计数与跳转目标用 int32 表示，因此要求折叠后操作数 < 2^31，
 *     且单个 run 长度 ≤ 2^31-1（超出会拆成多个操作，步数仍然正确）；
 *   - 步数计数器是 uint64，理论溢出点 2^64 步（现实中到不了）；
 *   - `,` 只从单一输入流读取（stdin 或 -i 指定的文件），不支持多路输入；
 *   - 括号配对错误只报告第一处（多余的 `]` 立即报；缺少 `]` 时报最内层
 *     那个未匹配的 `[`）；
 *   - 仅做 run-length 折叠，不识别 `[-]` 清零等语义模式（那会改变步数口径）。
 *
 * ----------------------------------------------------------------------------
 * 六、构建与用法
 * ----------------------------------------------------------------------------
 *   gcc -std=c99 -O2 -Wall -Wextra -o bf_run stage0/bf_run.c
 *   bf_run hello.bf
 *   bf_run --max-steps 1000000 --stats-json big.bf input.bin
 *   bf_run --check huge.bf          # 只解析校验，不执行
 * ========================================================================== */

#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif

#include <errno.h>
#include <stdint.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef _WIN32
/* 只取需要的 Windows API，并禁用 min/max 宏以免污染代码 */
#define WIN32_LEAN_AND_MEAN 1
#ifndef NOMINMAX
#define NOMINMAX 1
#endif
#include <fcntl.h>
#include <io.h>
#include <windows.h>
#else
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#endif

/* ==========================================================================
 * 0. 小工具
 * ========================================================================== */

/* 统一的致命错误出口：打印到 stderr 后以给定退出码结束进程 */
static void die(int code, const char *fmt, ...)
{
    va_list ap;
    fflush(stdout);
    fputs("[bf_run] error: ", stderr);
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    fflush(stderr);
    exit(code);
}

/* 带检查的 malloc：失败即致命错误 */
static void *xmalloc(size_t n)
{
    void *p;
    if (n == 0) {
        n = 1; /* 保证返回非 NULL，调用方可以放心 free */
    }
    p = malloc(n);
    if (p == NULL) {
        die(1, "out of memory (malloc %llu bytes)", (unsigned long long)n);
    }
    return p;
}

/* 单调时钟，单位秒（用于墙钟计时；不是 CPU 时间） */
static double now_seconds(void)
{
#ifdef _WIN32
    static LARGE_INTEGER freq;
    static int freq_ok = 0;
    LARGE_INTEGER c;
    if (!freq_ok) {
        if (!QueryPerformanceFrequency(&freq) || freq.QuadPart == 0) {
            freq.QuadPart = 1;
        }
        freq_ok = 1;
    }
    QueryPerformanceCounter(&c);
    return (double)c.QuadPart / (double)freq.QuadPart;
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return (double)clock() / (double)CLOCKS_PER_SEC;
    }
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
#endif
}

/* 判断 argv 元素是不是选项（单独的 "-" 视为位置参数） */
static int is_option(const char *s)
{
    return s[0] == '-' && s[1] != '\0';
}

/* ==========================================================================
 * 1. 程序文件的整块载入（大文件用 mmap）
 * ========================================================================== */

typedef struct {
    const unsigned char *data; /* 程序字节流（size == 0 时可为 NULL） */
    size_t size;               /* 字节数 */
#ifdef _WIN32
    HANDLE hfile; /* 文件句柄，NULL / INVALID_HANDLE_VALUE 表示无效 */
    HANDLE hmap;  /* 映射对象，NULL 表示未映射 */
#else
    int fd;     /* -1 表示未打开 */
    int mapped; /* 非 0 表示 data 来自 mmap */
#endif
    unsigned char *heap; /* 流式读入时的缓冲区，否则为 NULL */
} Blob;

/* 流式读取整个文件（用于管道 / 无法 mmap 的场景）；0 成功，-1 失败 */
static int blob_read_stream(FILE *f, Blob *b)
{
    size_t cap = 1u << 20; /* 1 MiB 起步，之后翻倍 */
    size_t len = 0;
    unsigned char *buf = (unsigned char *)xmalloc(cap);

    for (;;) {
        size_t n;
        if (len == cap) {
            unsigned char *nb;
            if (cap > ((size_t)-1) / 2) {
                free(buf);
                return -1;
            }
            cap *= 2;
            nb = (unsigned char *)realloc(buf, cap);
            if (nb == NULL) {
                free(buf);
                return -1;
            }
            buf = nb;
        }
        n = fread(buf + len, 1, cap - len, f);
        len += n;
        if (n == 0) {
            if (ferror(f)) {
                free(buf);
                return -1;
            }
            break; /* EOF */
        }
    }

    b->heap = buf;
    b->data = buf;
    b->size = len;
    return 0;
}

/* 载入程序文件；成功返回 0，失败返回 -1（错误信息由调用方打印） */
static int blob_load(Blob *b, const char *path)
{
    memset(b, 0, sizeof(*b));
#ifdef _WIN32
    {
        LARGE_INTEGER sz;
        FILE *f;
        int fd;
        int rc;

        b->hfile = CreateFileA(path, GENERIC_READ,
                               FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING,
                               FILE_ATTRIBUTE_NORMAL, NULL);
        if (b->hfile == INVALID_HANDLE_VALUE) {
            b->hfile = NULL;
            return -1;
        }
        if (!GetFileSizeEx(b->hfile, &sz)) {
            CloseHandle(b->hfile);
            b->hfile = NULL;
            return -1;
        }
        if (sz.QuadPart == 0) {
            return 0; /* 0 字节程序：合法，data 为 NULL、size 为 0 */
        }
        if (sz.QuadPart >= (LONGLONG)(1 << 20)) {
            /* 大文件优先 mmap：省一次几百 MB 的拷贝，也省一份常驻内存 */
            b->hmap = CreateFileMappingA(b->hfile, NULL, PAGE_READONLY, 0, 0, NULL);
            if (b->hmap != NULL) {
                void *v = MapViewOfFile(b->hmap, FILE_MAP_READ, 0, 0, 0);
                if (v != NULL) {
                    b->data = (const unsigned char *)v;
                    b->size = (size_t)sz.QuadPart;
                    return 0;
                }
                CloseHandle(b->hmap);
                b->hmap = NULL;
            }
        }
        /* 回退：把文件句柄包成 FILE* 走流式读 */
        fd = _open_osfhandle((intptr_t)b->hfile, _O_RDONLY | _O_BINARY);
        if (fd < 0) {
            CloseHandle(b->hfile);
            b->hfile = NULL;
            return -1;
        }
        f = _fdopen(fd, "rb");
        if (f == NULL) {
            _close(fd);
            b->hfile = NULL;
            return -1;
        }
        rc = blob_read_stream(f, b);
        fclose(f); /* 关闭 fd；_open_osfhandle 已把句柄所有权交给 fd */
        b->hfile = NULL;
        return rc;
    }
#else
    {
        struct stat st;
        int fd = open(path, O_RDONLY);
        if (fd < 0) {
            return -1;
        }
        if (fstat(fd, &st) != 0) {
            close(fd);
            return -1;
        }
        if (st.st_size > 0 && st.st_size >= (off_t)(1 << 20)) {
            void *v = mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
            if (v != MAP_FAILED) {
                b->fd = fd;
                b->mapped = 1;
                b->data = (const unsigned char *)v;
                b->size = (size_t)st.st_size;
                return 0;
            }
        }
        {
            FILE *f = fdopen(fd, "rb");
            int rc;
            if (f == NULL) {
                close(fd);
                return -1;
            }
            rc = blob_read_stream(f, b);
            fclose(f); /* 同时关闭 fd */
            return rc;
        }
    }
#endif
}

/* 释放 Blob 占用的所有资源；可重复调用 */
static void blob_free(Blob *b)
{
#ifdef _WIN32
    if (b->hmap != NULL) {
        if (b->data != NULL) {
            UnmapViewOfFile((LPCVOID)b->data);
        }
        CloseHandle(b->hmap);
    }
    if (b->hfile != NULL && b->hfile != INVALID_HANDLE_VALUE) {
        CloseHandle(b->hfile);
    }
#else
    if (b->mapped && b->data != NULL) {
        munmap((void *)b->data, b->size);
    }
    if (b->fd >= 0) {
        close(b->fd);
    }
#endif
    if (b->heap != NULL) {
        free(b->heap);
    }
    memset(b, 0, sizeof(*b));
#ifdef _WIN32
    b->hfile = NULL;
#else
    b->fd = -1;
#endif
}

/* ==========================================================================
 * 2. 指令表示
 * ========================================================================== */

/* 操作码：稠密的小整数，switch 会编译成跳转表 */
enum {
    OP_ADD = 0, /* 当前单元 += v（v 为有符号，按模 256 生效） */
    OP_MOVE,    /* 数据指针 += v（v 为有符号地址增量） */
    OP_OUT,     /* 输出当前单元 */
    OP_IN,      /* 读一字节到当前单元（EOF 写 0） */
    OP_JZ,      /* '[' —— 单元为 0 时跳到 v（匹配 ']' 的下一条） */
    OP_JNZ      /* ']' —— 单元非 0 时跳到 v（匹配 '[' 的下一条，即循环体开头） */
};

/* 一个折叠后的操作。8 字节，热循环里一次缓存行能装 8 个操作。 */
typedef struct {
    int32_t v;      /* OP_ADD/OP_MOVE: 有符号量; OP_JZ/OP_JNZ: 目标下标; 其它: 0 */
    uint8_t op;     /* 操作码 */
    uint8_t pad[3]; /* 显式补齐到 8 字节（只为布局稳定，不读不写语义） */
} Op;

/* ==========================================================================
 * 3. 第一遍：统计 + 括号校验
 * ========================================================================== */

typedef struct {
    size_t n_cmd;         /* 原始指令字符数（= 未折叠的指令条数） */
    size_t n_ops;         /* 折叠后的操作数 */
    int64_t max_depth;    /* 最大括号嵌套深度 */
    int balanced;         /* 括号是否配对（1/0） */
    size_t err_pos;       /* 出错的字节偏移（balanced==0 时有效） */
    size_t err_cmd;       /* 出错的指令序号（0 基；(size_t)-1 表示未知） */
    unsigned char err_ch; /* 出错的字符 */
    int err_known;        /* 出错位置是否已知 */
} ParseInfo;

/*
 * 扫描整个程序字节流，统计指令数 / 折叠后操作数 / 括号深度并校验配对。
 *
 * 折叠规则与第二遍（build_program）必须严格一致，否则分配尺寸会错：
 *   - 只有**相邻且字符相同**的 + - > < 才合并；
 *   - 非指令字符不打断 run（等价于「先剔除注释再折叠」）；
 *   - 单个 run 长度达到 INT32_MAX 时另起一个操作（步数仍然正确）。
 *
 * 返回 0 表示正常；返回 -1 表示括号不配对（ParseInfo 里已填好位置）。
 */
static int scan_program(const unsigned char *data, size_t size, int fold, ParseInfo *pi)
{
    size_t n_cmd = 0;
    size_t n_ops = 0;
    int64_t depth = 0;
    int64_t max_depth = 0;
    unsigned char last = 0; /* 上一个已发射的可折叠字符；0 表示没有 */
    int64_t run_len = 0;    /* 当前 run 已合并的字符数 */
    size_t *stack = NULL;   /* 记录未匹配 '[' 的字节偏移，仅用于报错 */
    size_t stack_cap = 0;
    size_t stack_len = 0;
    int stack_ok = 1;       /* 栈分配失败后退化为「只数深度、不记位置」 */
    size_t i;

    memset(pi, 0, sizeof(*pi));

    for (i = 0; i < size; i++) {
        unsigned char c = data[i];
        switch (c) {
        case '+':
        case '-':
        case '>':
        case '<':
            n_cmd++;
            if (!fold || last != c || run_len >= (int64_t)INT32_MAX) {
                n_ops++;
                last = c;
                run_len = 0;
            }
            run_len++;
            break;

        case '.':
        case ',':
        case '[':
        case ']':
            n_cmd++;
            n_ops++;
            last = 0;
            run_len = 0;
            if (c == '[') {
                depth++;
                if (depth > max_depth) {
                    max_depth = depth;
                }
                if (stack_ok) {
                    if (stack_len == stack_cap) {
                        size_t ncap = stack_cap ? stack_cap * 2 : 256;
                        size_t *ns = NULL;
                        if (ncap <= stack_cap || ncap > ((size_t)1 << 24)) {
                            stack_ok = 0; /* 深度异常大：放弃记位置，但深度仍正确 */
                        } else {
                            ns = (size_t *)realloc(stack, ncap * sizeof(size_t));
                            if (ns == NULL) {
                                stack_ok = 0;
                            } else {
                                stack = ns;
                                stack_cap = ncap;
                            }
                        }
                    }
                    if (stack_ok) {
                        stack[stack_len] = i;
                    }
                }
                if (stack_ok) {
                    stack_len++;
                }
            } else if (c == ']') {
                if (depth == 0) {
                    /* 多出来的 ']'：立刻报错 */
                    pi->balanced = 0;
                    pi->err_ch = c;
                    pi->err_pos = i;
                    pi->err_cmd = n_cmd - 1;
                    pi->err_known = 1;
                    pi->n_cmd = n_cmd;
                    pi->n_ops = n_ops;
                    pi->max_depth = max_depth;
                    free(stack);
                    return -1;
                }
                depth--;
                if (stack_ok && stack_len > 0) {
                    stack_len--;
                }
            }
            break;

        default:
            /* 注释字符：不参与折叠、也不打断 run */
            break;
        }
    }

    pi->n_cmd = n_cmd;
    pi->n_ops = n_ops;
    pi->max_depth = max_depth;

    if (depth != 0) {
        pi->balanced = 0;
        pi->err_ch = '[';
        pi->err_known = (stack_ok && stack_len > 0);
        pi->err_cmd = (size_t)-1;
        if (pi->err_known) {
            pi->err_pos = stack[stack_len - 1]; /* 最内层未匹配的 '[' */
        }
        free(stack);
        return -1;
    }

    pi->balanced = 1;
    free(stack);
    return 0;
}

/* ==========================================================================
 * 4. 第二遍：发射折叠后的操作 + 填跳转表
 * ========================================================================== */

/*
 * 把原始字节流编译成操作数组 ops[0 .. n_ops)，并把括号跳转目标填进 v：
 *   '[' —— v = 匹配的 ']' 的下标 + 1（单元为 0 时直接落到循环之后）
 *   ']' —— v = 匹配的 '[' 的下标 + 1（单元非 0 时跳回循环体开头）
 *
 * 关于 ']' 的目标为何是 '[' 的**下一条**而不是 '[' 本身：
 * `]` 刚刚确认过单元非 0，所以紧接着重新求值 `[` 必然不会跳走，
 * 因此「跳到 [' 之后」与「跳到 '[' 本身」完全等价，但少一次派发 ——
 * 循环回边是 BF 里最热的路径，这一处优化对总派发数影响显著。
 * 同时它让步数口径与经典朴素解释器严格一致（见文件头第二节）。
 *
 * bstack 是大小 >= max_depth 的临时数组，由调用方分配。
 *
 * 前提：scan_program 已确认括号配对、且 n_ops 与折叠规则一致。
 */
static void build_program(const unsigned char *data, size_t size, int fold, Op *ops,
                         size_t n_ops, int32_t *bstack)
{
    size_t o = 0;           /* 已发射操作数 */
    size_t sp = 0;          /* 括号栈深度 */
    unsigned char last = 0; /* 上一个可折叠字符 */
    int64_t run_len = 0;    /* 当前 run 的长度 */
    size_t i;

    for (i = 0; i < size; i++) {
        unsigned char c = data[i];
        if (c == '+' || c == '-' || c == '>' || c == '<') {
            int32_t d = (c == '+' || c == '>') ? 1 : -1;
            if (fold && last == c && o > 0 && run_len < (int64_t)INT32_MAX) {
                ops[o - 1].v += d; /* 折叠进上一个操作 */
                run_len++;
            } else {
                ops[o].v = d;
                ops[o].op = (uint8_t)((c == '+' || c == '-') ? OP_ADD : OP_MOVE);
                o++;
                last = c;
                run_len = 1;
            }
        } else if (c == '.') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_OUT;
            o++;
            last = 0;
            run_len = 0;
        } else if (c == ',') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_IN;
            o++;
            last = 0;
            run_len = 0;
        } else if (c == '[') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_JZ;
            bstack[sp++] = (int32_t)o;
            o++;
            last = 0;
            run_len = 0;
        } else if (c == ']') {
            int32_t open;
            sp--;
            open = bstack[sp];
            ops[o].v = open + 1; /* 跳到 '[' 的下一条：条件已被 ']' 验证过 */
            ops[o].op = (uint8_t)OP_JNZ;
            ops[open].v = (int32_t)(o + 1);
            o++;
            last = 0;
            run_len = 0;
        }
        /* 其它字符是注释，跳过 */
    }

    /* 自检：两遍的折叠规则必须给出完全一致的尺寸，否则内存已经越界了 */
    if (o != n_ops) {
        die(1, "internal error: emitted %llu ops, expected %llu",
            (unsigned long long)o, (unsigned long long)n_ops);
    }
    if (sp != 0) {
        die(2, "internal error: bracket stack not empty after build");
    }
}

/* ==========================================================================
 * 5. 磁带（双向可增长、零初始化）
 * ========================================================================== */

typedef struct {
    unsigned char *mem; /* 分配区 */
    size_t cap;         /* 分配字节数（= hi - lo） */
    int64_t lo;         /* mem[0] 对应的地址 */
    int64_t hi;         /* mem[cap-1] 对应地址 + 1 */
    size_t max_cap;     /* 跨度上限（0 = 不限制） */
} Tape;

/*
 * 确保地址 addr 可访问，必要时重新分配。
 *
 * 增长策略：容量按 2 倍几何增长（且保证 >= 当前跨度的 2 倍），
 * 所以「一路向右」的程序也只需要 O(log n) 次 realloc。
 * 旧数据**只拷贝真正被触及过的区间 [amin, amax]** —— 区间外一定是 0，
 * 而新缓冲区来自 calloc，本来就是 0。
 *
 * max_cap 是跨度上限：need > max_cap 时直接报错（不静默截断）。
 * 返回 0 成功，-1 失败（已打印错误信息）。
 */
static int tape_ensure(Tape *t, int64_t addr, int64_t amin, int64_t amax)
{
    int64_t need_lo = (t->cap != 0) ? t->lo : 0;
    int64_t need_hi = (t->cap != 0) ? t->hi : 0;
    int64_t span = (t->cap != 0) ? (t->hi - t->lo) : 0;
    int64_t need;
    int64_t newcap;
    int64_t new_lo;
    unsigned char *nm;

    if (addr < need_lo) {
        need_lo = addr;
    }
    if (addr >= need_hi) {
        need_hi = addr + 1;
    }
    need = need_hi - need_lo;

    if (t->cap == 0) {
        newcap = 1 << 16; /* 初始 64 KiB */
    } else {
        newcap = (int64_t)((t->cap > (size_t)INT64_MAX) ? INT64_MAX : t->cap);
        if (span <= INT64_MAX / 2 && newcap < span * 2) {
            newcap = span * 2;
        }
    }
    while (newcap < need) {
        if (newcap > INT64_MAX / 2) {
            newcap = need;
            break;
        }
        newcap *= 2;
    }
    if (t->max_cap != 0) {
        if (need > (int64_t)t->max_cap) {
            fprintf(stderr,
                    "[bf_run] error: tape needs %lld bytes of span but --max-tape is %llu\n",
                    (long long)need, (unsigned long long)t->max_cap);
            return -1;
        }
        if (newcap > (int64_t)t->max_cap) {
            newcap = (int64_t)t->max_cap;
        }
    }
    if (newcap < need || newcap <= 0) {
        fprintf(stderr, "[bf_run] error: tape span %lld bytes is not allocatable\n",
                (long long)need);
        return -1;
    }
    if ((uint64_t)newcap > (uint64_t)SIZE_MAX) {
        fprintf(stderr, "[bf_run] error: tape span %lld bytes overflows size_t\n",
                (long long)need);
        return -1;
    }

    /*
     * 新起点。
     *
     * 首次分配（span == 0）时**必须把地址 0 钉在缓冲区开头**，不能居中：
     * 居中会让「0 左边那半个缓冲区」变成永远用不上的空白，而它照样计入
     * --max-tape 的跨度上限。实测后果是 --max-tape 1000 配一个只用到地址
     * 999 的程序会误报失败（跨度算成 1499 > 1000）。BF 的磁带从 0 开始、
     * 绝大多数程序只向右走，把整个容量留给增长方向才是对的；真往左走时
     * 下面的几何增长会自然扩展左侧。
     *
     * 后续扩容才做居中：让旧数据两侧各有增长余量，减少 realloc 次数。
     */
    if (span == 0) {
        new_lo = need_lo;
    } else {
        new_lo = t->lo - (newcap - span) / 2;
    }
    if (new_lo > need_lo) {
        new_lo = need_lo;
    }
    if (new_lo < need_hi - newcap) {
        new_lo = need_hi - newcap;
    }

    nm = (unsigned char *)calloc((size_t)newcap, 1);
    if (nm == NULL) {
        fprintf(stderr, "[bf_run] error: out of memory (tape %lld bytes)\n",
                (long long)newcap);
        return -1;
    }
    if (t->mem != NULL) {
        /* 只搬「被触及」的区间，并夹到旧缓冲区的有效范围内 */
        int64_t c0 = amin;
        int64_t c1 = amax + 1;
        if (c0 < t->lo) {
            c0 = t->lo;
        }
        if (c1 > t->hi) {
            c1 = t->hi;
        }
        if (c1 > c0) {
            memcpy(nm + (size_t)(c0 - new_lo), t->mem + (size_t)(c0 - t->lo),
                   (size_t)(c1 - c0));
        }
        free(t->mem);
    }
    t->mem = nm;
    t->cap = (size_t)newcap;
    t->lo = new_lo;
    t->hi = new_lo + newcap;
    return 0;
}

/* ==========================================================================
 * 6. 带缓冲的输出 / 输入
 * ========================================================================== */

#define IO_BUF_SIZE (1u << 16) /* 64 KiB */

typedef struct {
    FILE *f;
    unsigned char *buf;
    size_t len;
    uint64_t total; /* 已写出的字节数（统计用） */
} OutBuf;

/* 把缓冲内容写出并 fflush；0 成功，-1 失败 */
static int ob_flush(OutBuf *o)
{
    if (o->len != 0) {
        size_t w = fwrite(o->buf, 1, o->len, o->f);
        if (w != o->len) {
            o->len = 0;
            return -1;
        }
        o->len = 0;
    }
    if (fflush(o->f) != 0) {
        return -1;
    }
    return 0;
}

/* Use stdio buffering directly: a full-buffer fread waits for more lines
 * on terminals and for EOF on pipes whose writer is still open. */
static int ib_getc(FILE *in)
{
    int c = fgetc(in);
    return c == EOF ? -1 : c;
}

/* ==========================================================================
 * 7. 运行期统计
 * ========================================================================== */

typedef enum {
    STOP_NORMAL = 0,
    STOP_LIMIT, /* 超过 --max-steps → 退出码 3 */
    STOP_TAPE,  /* 磁带越界 / 分配失败 → 退出码 1 */
    STOP_IO     /* 输入输出错误 → 退出码 1 */
} StopReason;

typedef struct {
    uint64_t steps;      /* 步数（逐字符语义，与折叠无关） */
    uint64_t dispatched; /* 实际派发的折叠操作数 */
    int64_t min_addr;    /* 到达过的最小地址 */
    int64_t max_addr;    /* 到达过的最大地址 */
    StopReason stop;
    double run_seconds;
} RunStats;

/* 把 steps/s 格式化成易读字符串 */
static void fmt_rate(char *buf, size_t n, double rate)
{
    if (rate >= 1e9) {
        snprintf(buf, n, "%.2f G steps/s", rate / 1e9);
    } else if (rate >= 1e6) {
        snprintf(buf, n, "%.2f M steps/s", rate / 1e6);
    } else if (rate >= 1e3) {
        snprintf(buf, n, "%.2f K steps/s", rate / 1e3);
    } else {
        snprintf(buf, n, "%.1f steps/s", rate);
    }
}

/* ==========================================================================
 * 8. 配置与命令行
 * ========================================================================== */

typedef struct {
    const char *prog_path;
    const char *input_path;
    const char *output_path;
    const char *dump_path;
    uint64_t prog_bytes; /* 程序文件字节数（统计用） */
    uint64_t max_steps;  /* 0 = 无限 */
    size_t max_tape;     /* 0 = 不限制 */
    int fold;            /* 1 = 折叠（默认） */
    int quiet;
    int stats_json;
    int check_only;
    int allow_negative;
} Config;

static void usage(FILE *f)
{
    fputs(
        "bf_run - standard Brainfuck (stage0) interpreter, C99, gcc -O2\n"
        "\n"
        "Usage:\n"
        "  bf_run [options] program.bf [input-file]\n"
        "\n"
        "Positional arguments:\n"
        "  program.bf            Brainfuck program file (required)\n"
        "  input-file            data fed to ',' instructions (same as -i)\n"
        "\n"
        "Options:\n"
        "  -o, --output FILE     write program output to FILE instead of stdout\n"
        "  -i, --input FILE      read ',' input from FILE instead of stdin\n"
        "      --max-steps N     abort (exit 3) once more than N steps ran (0 = unlimited)\n"
        "      --max-tape N      tape span limit in bytes (default 67108864 = 1<<26, 0 = unlimited)\n"
        "      --allow-negative  let the data pointer go below address 0 (tape grows left)\n"
        "      --no-fold         disable run-length folding of + - > < (same steps, slower)\n"
        "      --dump-tape FILE  at exit write tape cells [min..max] as raw bytes to FILE\n"
        "      --stats-json      print run statistics as JSON on stderr\n"
        "      --quiet           suppress human-readable statistics (--stats-json\n"
        "                        still emits its JSON line when explicitly given)\n"
        "      --check           parse + validate only (no execution);\n"
        "                        exit 0 = OK, 2 = unbalanced brackets\n"
        "  -h, --help            show this help\n"
        "\n"
        "Step definition (IMPORTANT):\n"
        "  One step = one executed command character (+ - > < . , [ ]).\n"
        "  The interpreter folds runs of identical + - > < into counted ops for\n"
        "  speed, but the step counter always adds the ORIGINAL repeat count, so\n"
        "  --no-fold and folded mode report IDENTICAL step counts. '+' and '-'\n"
        "  never cancel each other. Each evaluation of '[' and ']' counts 1 step,\n"
        "  so the reported step count equals what a naive per-character\n"
        "  interpreter would execute. The dispatched (folded) op count is\n"
        "  reported separately as a speed metric. --max-steps is checked per\n"
        "  folded op, so one folded op (e.g. 1000 x '+') is counted as a whole\n"
        "  before the check; the reported step count is then CLAMPED to exactly\n"
        "  the limit, so folded and --no-fold runs report the same number.\n"
        "\n"
        "Exit codes:\n"
        "  0 ok, 1 runtime/IO/allocation error, 2 parse error (bad brackets),\n"
        "  3 --max-steps exceeded\n"
        "\n"
        "Examples:\n"
        "  bf_run hello.bf\n"
        "  bf_run --stats-json --max-steps 2000000 big.bf input.bin\n"
        "  bf_run --check huge_program.bf\n"
        "  bf_run --no-fold --quiet prog.bf\n",
        f);
}

/*
 * 取选项值：支持「--opt=v」与「--opt v」两种写法。
 * 不匹配返回 NULL；匹配但缺值则直接报错退出。
 */
static const char *opt_value(const char *arg, const char *name, int argc, char **argv,
                             int *i)
{
    size_t n = strlen(name);
    if (strncmp(arg, name, n) != 0) {
        return NULL;
    }
    if (arg[n] == '=') {
        return arg + n + 1;
    }
    if (arg[n] == '\0') {
        if (*i + 1 >= argc) {
            die(1, "option %s requires a value", name);
        }
        return argv[++(*i)];
    }
    return NULL; /* 只是前缀相同 */
}

/* 解析无符号整数（允许 0x 前缀）；非法则报错退出 */
static uint64_t parse_u64(const char *s, const char *what)
{
    char *end = NULL;
    unsigned long long v;
    if (s[0] == '-' || s[0] == '+') {
        /* strtoull 会静默接受负号并回绕，这里显式拒绝，避免 --max-steps -1
           变成天文数字这种「看着能跑、其实没限制」的坑 */
        die(1, "invalid value for %s: '%s' (must be a non-negative integer)", what, s);
    }
    errno = 0;
    v = strtoull(s, &end, 0);
    if (errno != 0 || end == s || end == NULL || *end != '\0') {
        die(1, "invalid value for %s: '%s'", what, s);
    }
    return (uint64_t)v;
}

/* 解析命令行并填充 Config；--help 直接退出 */
static void parse_args(int argc, char **argv, Config *cfg)
{
    int npos = 0;
    const char *pos[2] = {NULL, NULL};
    const char *v;
    int i;

    memset(cfg, 0, sizeof(*cfg));
    cfg->max_steps = 0;
    cfg->max_tape = (size_t)1 << 26; /* 默认 64 MiB 跨度上限 */
    cfg->fold = 1;

    for (i = 1; i < argc; i++) {
        const char *arg = argv[i];

        if (strcmp(arg, "--help") == 0 || strcmp(arg, "-h") == 0) {
            usage(stdout);
            exit(0);
        }
        if (strcmp(arg, "--check") == 0) {
            cfg->check_only = 1;
            continue;
        }
        if (strcmp(arg, "--no-fold") == 0) {
            cfg->fold = 0;
            continue;
        }
        if (strcmp(arg, "--quiet") == 0) {
            cfg->quiet = 1;
            continue;
        }
        if (strcmp(arg, "--stats-json") == 0) {
            cfg->stats_json = 1;
            continue;
        }
        if (strcmp(arg, "--allow-negative") == 0) {
            cfg->allow_negative = 1;
            continue;
        }
        if ((v = opt_value(arg, "-o", argc, argv, &i)) != NULL ||
            (v = opt_value(arg, "--output", argc, argv, &i)) != NULL) {
            cfg->output_path = v;
            continue;
        }
        if ((v = opt_value(arg, "-i", argc, argv, &i)) != NULL ||
            (v = opt_value(arg, "--input", argc, argv, &i)) != NULL) {
            cfg->input_path = v;
            continue;
        }
        if ((v = opt_value(arg, "--max-steps", argc, argv, &i)) != NULL) {
            cfg->max_steps = parse_u64(v, "--max-steps");
            continue;
        }
        if ((v = opt_value(arg, "--max-tape", argc, argv, &i)) != NULL) {
            uint64_t n = parse_u64(v, "--max-tape");
            if (n > (uint64_t)SIZE_MAX) {
                die(1, "--max-tape value too large");
            }
            cfg->max_tape = (size_t)n;
            continue;
        }
        if ((v = opt_value(arg, "--dump-tape", argc, argv, &i)) != NULL) {
            cfg->dump_path = v;
            continue;
        }
        if (is_option(arg)) {
            die(1, "unknown option '%s' (try --help)", arg);
        }
        if (npos >= 2) {
            die(1, "too many positional arguments: '%s' (already have '%s', '%s')", arg,
                pos[0] != NULL ? pos[0] : "", pos[1] != NULL ? pos[1] : "");
        }
        pos[npos++] = arg;
    }

    if (npos < 1) {
        usage(stderr);
        die(1, "no program file given");
    }
    cfg->prog_path = pos[0];
    if (npos == 2) {
        if (cfg->input_path != NULL) {
            die(1, "input file given twice ('%s' and '%s')", cfg->input_path, pos[1]);
        }
        cfg->input_path = pos[1];
    }
}

/* ==========================================================================
 * 9. 解释执行
 * ========================================================================== */

/*
 * 主循环。
 *
 * 热点约定：
 *   - mem / cap / lo / off / a 都是局部变量，GCC 会把它们放在寄存器里；
 *     只有磁带需要扩容时才同步回 Tape 结构体、取回新值；
 *   - 数据指针同时用两种形式维护：a（绝对地址，统计与报错用）与
 *     off（在 mem 中的下标，边界检查只需一次无符号比较）；
 *   - 单元运算统一走无符号算术：
 *       *cp = (unsigned char)((unsigned)*cp + (unsigned)ip->v);
 *     对 v 的正负与大小都正确，且不会触发有符号溢出（UB）。
 */
/* Collapse short transfer loops such as [-<+>>+<]. Only touch cells
 * already visited, so growth, bounds errors and address stats stay exact.
 * Fall back to normal dispatch when a step limit cuts through the loop. */
static uint64_t transfer_loop(const Op *ip, size_t count, unsigned char *cell,
                              int64_t left, int64_t right, uint64_t budget)
{
    int64_t pos = 0;
    uint64_t cost = 1; /* closing bracket */
    unsigned n = *cell;
    if (count < 3 || count > 12 || ip[1].op != OP_ADD || ip[1].v != -1)
        return 0;
    for (size_t j = 1; j < count - 1; ++j) {
        int64_t v = ip[j].v;
        if (ip[j].op == OP_MOVE) {
            pos += v;
            if (pos < left || pos > right) return 0;
        } else if (ip[j].op != OP_ADD || (j != 1 && pos == 0)) {
            return 0;
        }
        cost += (uint64_t)(v < 0 ? -v : v);
    }
    cost = 1 + n * cost;
    if (pos != 0 || cost > budget) return 0;
    for (size_t j = 2; j < count - 1; ++j) {
        if (ip[j].op == OP_MOVE) pos += ip[j].v;
        else cell[pos] += n * (unsigned)ip[j].v;
    }
    *cell = 0;
    return cost;
}

static int run_program(const Config *cfg, const Op *ops, size_t n_ops, Tape *tape,
                       OutBuf *ob, FILE *in, RunStats *st)
{
    double t0;
    size_t pc = 0;
    int64_t a = 0;  /* 当前地址 */
    size_t off = 0; /* 当前地址在 mem 中的下标 */
    unsigned char *mem;
    size_t cap;
    int64_t lo;
    int64_t amin = 0;
    int64_t amax = 0;
    uint64_t steps = 0;
    uint64_t dispatched = 0;
    uint64_t max_steps = (cfg->max_steps == 0) ? UINT64_MAX : cfg->max_steps;
    int rc = 0;

    memset(st, 0, sizeof(*st));
    st->min_addr = 0;
    st->max_addr = 0;

    /* 初始磁带：地址 0 钉在缓冲区开头，容量全部留给向右增长（见 tape_ensure） */
    tape->cap = 0;
    tape->lo = 0;
    tape->hi = 0;
    tape->mem = NULL;
    tape->max_cap = cfg->max_tape;
    if (tape_ensure(tape, 0, 0, 0) != 0) {
        st->stop = STOP_TAPE;
        return 1;
    }
    mem = tape->mem;
    cap = tape->cap;
    lo = tape->lo;
    off = (size_t)(0 - lo);

    t0 = now_seconds();

    while (pc < n_ops) {
        const Op *ip = &ops[pc];
        switch ((int)ip->op) {
        case OP_ADD: {
            unsigned char *cp = mem + off;
            uint64_t cnt = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : (int64_t)ip->v);
            *cp = (unsigned char)((unsigned)*cp + (unsigned)ip->v);
            steps += cnt;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        }
        case OP_MOVE: {
            int64_t na = a + (int64_t)ip->v;
            uint64_t cnt = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : (int64_t)ip->v);
            if (na < 0 && !cfg->allow_negative) {
                fprintf(stderr,
                        "[bf_run] error: data pointer moved below address 0 "
                        "(op #%llu, address %lld); use --allow-negative to permit it\n",
                        (unsigned long long)pc, (long long)a);
                st->stop = STOP_TAPE;
                goto stop_loop;
            }
            off = (size_t)(na - lo);
            if (off >= cap) {
                /* 越界：扩容（这里才需要把局部变量同步回结构体） */
                tape->mem = mem;
                tape->cap = cap;
                tape->lo = lo;
                if (tape_ensure(tape, na, amin, amax) != 0) {
                    st->stop = STOP_TAPE;
                    goto stop_loop;
                }
                mem = tape->mem;
                cap = tape->cap;
                lo = tape->lo;
                off = (size_t)(na - lo);
            }
            a = na;
            if (a < amin) {
                amin = a;
            }
            if (a > amax) {
                amax = a;
            }
            steps += cnt;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        }
        case OP_OUT:
            if (ob->len == IO_BUF_SIZE) {
                if (ob_flush(ob) != 0) {
                    st->stop = STOP_IO;
                    goto stop_loop;
                }
            }
            ob->buf[ob->len++] = mem[off];
            ob->total++;
            steps++;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        case OP_IN: {
            int ch = ib_getc(in);
            mem[off] = (unsigned char)((ch < 0) ? 0 : ch);
            steps++;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        }
        case OP_JZ:
            if (cfg->fold && mem[off] > 1) {
                uint64_t cost = transfer_loop(ip, (size_t)ip->v - pc, mem + off,
                                              amin - a, amax - a, max_steps - steps);
                if (cost) {
                    steps += cost;
                    dispatched++;
                    pc = (size_t)ip->v;
                    break;
                }
            }
            /* '[' ：单元为 0 就跳到匹配 ']' 之后 */
            if (mem[off] == 0) {
                pc = (size_t)ip->v;
            } else {
                pc++;
            }
            steps++;
            dispatched++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        case OP_JNZ:
            /* ']' ：单元非 0 就跳回匹配 '[' 的下一条（循环体开头） */
            if (mem[off] != 0) {
                pc = (size_t)ip->v;
            } else {
                pc++;
            }
            steps++;
            dispatched++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        default:
            /* 理论上不可达：操作码只由 build_program 生成 */
            fprintf(stderr, "[bf_run] error: corrupt opcode %u at op #%llu\n",
                    (unsigned)ip->op, (unsigned long long)pc);
            st->stop = STOP_TAPE;
            goto stop_loop;
        }
    }
    st->stop = STOP_NORMAL;

stop_loop:
    st->run_seconds = now_seconds() - t0;

    /*
     * 步数在 --max-steps 中止时**夹紧到上限**。
     *
     * 原因：折叠操作是原子计步的（一个 `+`×1000 一次加 1000），所以中止点
     * 相对上限最多溢出「一个折叠操作的计数」，而这个溢出量**依折叠方式而变**
     * —— 同一个程序折叠模式报 80000002、--no-fold 报 80000001，两者不等，
     * 恰好破坏「步数与优化无关」这条核心约定（实测在 tic_tac_toe.bf 上复现）。
     *
     * 语义上也应该夹紧：朴素解释器执行满 N 步后，是在**准备执行第 N+1 步**时
     * 才被叫停的，因此「已执行步数」就是 N。夹到上限让两种模式的步数逐位相同，
     * 也让「本次运行 = 前 N 步」这个定义成立。
     */
    if (steps > max_steps) {
        steps = max_steps;
    }
    st->steps = steps;
    st->dispatched = dispatched;
    st->min_addr = amin;
    st->max_addr = amax;
    tape->mem = mem;
    tape->cap = cap;
    tape->lo = lo;

    if (st->stop == STOP_LIMIT) {
        fprintf(stderr,
                "[bf_run] error: step limit exceeded (--max-steps %llu, ran %llu steps)\n",
                (unsigned long long)cfg->max_steps, (unsigned long long)steps);
        rc = 3;
    } else if (st->stop == STOP_IO) {
        fprintf(stderr, "[bf_run] error: I/O failure while writing output\n");
        rc = 1;
    } else if (st->stop == STOP_TAPE) {
        rc = 1;
    }
    return rc;
}

/* ==========================================================================
 * 10. 收尾：dump 磁带、打印统计
 * ========================================================================== */

/* 把磁带 [amin .. amax] 原样写到文件（二进制）；0 成功，-1 失败 */
static int dump_tape(const Tape *t, int64_t amin, int64_t amax, const char *path)
{
    FILE *f;
    size_t n;
    const unsigned char *p;

    if (t->mem == NULL) {
        return 0;
    }
    if (amin < t->lo) {
        amin = t->lo;
    }
    if (amax > t->hi - 1) {
        amax = t->hi - 1;
    }
    if (amax < amin) {
        return 0;
    }
    n = (size_t)(amax - amin + 1);
    p = t->mem + (size_t)(amin - t->lo);

    f = fopen(path, "wb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot open --dump-tape file '%s': %s\n", path,
                strerror(errno));
        return -1;
    }
    {
        size_t done = 0;
        while (done < n) {
            size_t chunk = n - done;
            if (chunk > (1u << 20)) {
                chunk = (1u << 20);
            }
            if (fwrite(p + done, 1, chunk, f) != chunk) {
                fprintf(stderr, "[bf_run] error: write failed for --dump-tape '%s'\n",
                        path);
                fclose(f);
                return -1;
            }
            done += chunk;
        }
    }
    if (fclose(f) != 0) {
        fprintf(stderr, "[bf_run] error: cannot close --dump-tape file '%s'\n", path);
        return -1;
    }
    return 0;
}

/* 打印一次运行的统计信息；--quiet 时什么都不打印
 *
 * --quiet 与 --stats-json 同时出现时**以 --stats-json 为准**：后者是显式
 * 要求「输出机器可读统计」，把它静默吞掉会让调用脚本拿到空 stderr 却
 * 以为拿到了数据。--quiet 只压制人类可读的那段。
 */
static void print_stats(const Config *cfg, const ParseInfo *pi, const RunStats *st,
                        const Tape *tape, uint64_t out_bytes, double parse_seconds,
                        double load_seconds)
{
    double rate = st->run_seconds > 0.0 ? (double)st->steps / st->run_seconds : 0.0;
    double wall = load_seconds + parse_seconds + st->run_seconds;
    char rbuf[64];

    if (cfg->quiet && !cfg->stats_json) {
        return;
    }
    /*
     * 极短运行（折叠后可能只有几千次派发，耗时在几十纳秒级）受定时器噪声
     * 支配，算出来的「每秒步数」会离谱到 1e14 这种量级。低于 0.1 ms 的
     * 运行不报速率，直接标注 n/a；JSON 里 steps_per_second 记为 -1，
     * 调用方应改看 steps 或加长程序。
     */
    if (st->run_seconds < 1e-4) {
        rate = -1.0;
        snprintf(rbuf, sizeof(rbuf), "n/a (run too short to time reliably)");
    } else {
        fmt_rate(rbuf, sizeof(rbuf), rate);
    }

    if (cfg->stats_json) {
        fprintf(stderr,
                "{\"steps\":%llu,\"dispatched_ops\":%llu,\"program_ops\":%llu,"
                "\"program_commands\":%llu,\"program_bytes\":%llu,"
                "\"min_addr\":%lld,\"max_addr\":%lld,\"tape_span\":%llu,"
                "\"tape_capacity\":%llu,\"output_bytes\":%llu,"
                "\"load_seconds\":%.6f,\"parse_seconds\":%.6f,\"run_seconds\":%.6f,"
                "\"wall_seconds\":%.6f,"
                "\"steps_per_second\":%.0f,\"stop\":\"%s\"}\n",
                (unsigned long long)st->steps, (unsigned long long)st->dispatched,
                (unsigned long long)pi->n_ops, (unsigned long long)pi->n_cmd,
                (unsigned long long)cfg->prog_bytes, (long long)st->min_addr,
                (long long)st->max_addr,
                (unsigned long long)(st->max_addr - st->min_addr + 1),
                (unsigned long long)tape->cap, (unsigned long long)out_bytes,
                load_seconds, parse_seconds, st->run_seconds, wall, rate,
                st->stop == STOP_NORMAL
                    ? "normal"
                    : (st->stop == STOP_LIMIT ? "max_steps"
                                              : (st->stop == STOP_TAPE ? "tape" : "io")));
        return;
    }

    fprintf(stderr, "[bf_run] program   : %llu bytes, %llu commands, %llu folded ops (%s)\n",
            (unsigned long long)cfg->prog_bytes, (unsigned long long)pi->n_cmd,
            (unsigned long long)pi->n_ops, cfg->fold ? "folded" : "no-fold");
    fprintf(stderr, "[bf_run] executed  : %llu ops dispatched, %llu steps\n",
            (unsigned long long)st->dispatched, (unsigned long long)st->steps);
    fprintf(stderr, "[bf_run] tape      : min=%lld max=%lld span=%llu cap=%llu\n",
            (long long)st->min_addr, (long long)st->max_addr,
            (unsigned long long)(st->max_addr - st->min_addr + 1),
            (unsigned long long)tape->cap);
    fprintf(stderr, "[bf_run] output    : %llu bytes\n", (unsigned long long)out_bytes);
    fprintf(stderr,
            "[bf_run] time      : load=%.3f s parse=%.3f s run=%.3f s total=%.3f s\n",
            load_seconds, parse_seconds, st->run_seconds, wall);
    fprintf(stderr, "[bf_run] speed     : %s\n", rbuf);
}

/* 打印 --check 的结果（stdout） */
static void print_check(const Config *cfg, const ParseInfo *pi, size_t prog_bytes)
{
    /* 估算内存：操作数组 + 括号栈 + 磁带上限（程序正文会被释放） */
    uint64_t ops_bytes = (uint64_t)pi->n_ops * (uint64_t)sizeof(Op);
    uint64_t tape_bytes = (uint64_t)cfg->max_tape;
    uint64_t dstack_bytes = (uint64_t)(pi->max_depth > 0 ? pi->max_depth : 0) *
                            (uint64_t)sizeof(int32_t);

    printf("check: OK\n");
    printf("  file_bytes       : %llu\n", (unsigned long long)prog_bytes);
    printf("  commands         : %llu\n", (unsigned long long)pi->n_cmd);
    printf("  folded_ops       : %llu%s\n", (unsigned long long)pi->n_ops,
           cfg->fold ? "" : "  (folding disabled)");
    printf("  brackets_ok      : yes\n");
    printf("  max_bracket_depth: %lld\n", (long long)pi->max_depth);
    printf("  est_memory_ops   : %llu bytes\n", (unsigned long long)ops_bytes);
    printf("  est_memory_bstack: %llu bytes\n", (unsigned long long)dstack_bytes);
    printf("  est_memory_tape  : %llu bytes (from --max-tape)\n",
           (unsigned long long)tape_bytes);
    printf("  est_memory_total : %llu bytes\n",
           (unsigned long long)(ops_bytes + dstack_bytes + tape_bytes));
}

/* 打印括号错误 */
static void report_bracket_error(const ParseInfo *pi)
{
    if (pi->err_ch == ']') {
        fprintf(stderr,
                "[bf_run] parse error: unmatched ']' at byte offset %llu (command #%llu)\n",
                (unsigned long long)pi->err_pos, (unsigned long long)pi->err_cmd);
    } else if (pi->err_known) {
        fprintf(stderr,
                "[bf_run] parse error: unmatched '[' at byte offset %llu "
                "(this is the innermost one)\n",
                (unsigned long long)pi->err_pos);
    } else {
        fprintf(stderr, "[bf_run] parse error: unmatched '[' (position unknown)\n");
    }
    fprintf(stderr, "[bf_run] hint: every '[' needs a matching ']'; "
                    "use --check for a quick validation\n");
}

/* ==========================================================================
 * 11. main
 * ========================================================================== */

int main(int argc, char **argv)
{
    Config cfg;
    Blob blob;
    ParseInfo pi;
    Op *ops = NULL;
    int32_t *bstack = NULL;
    Tape tape;
    OutBuf ob;
    RunStats st;
    FILE *outf = stdout;
    FILE *inf = stdin;
    double t_load0;
    double t_parse0;
    double load_seconds;
    double parse_seconds;
    int exit_code = 0;

#ifdef _WIN32
    /* 二进制模式：否则 0x0A 会被写成 0D 0A，0x1A 会被当成 EOF */
    _setmode(_fileno(stdout), _O_BINARY);
    _setmode(_fileno(stdin), _O_BINARY);
#endif

    parse_args(argc, argv, &cfg);

    /* ---- 载入程序 ---- */
    t_load0 = now_seconds();
    if (blob_load(&blob, cfg.prog_path) != 0) {
#ifdef _WIN32
        die(1, "cannot read program file '%s' (open/read failed)", cfg.prog_path);
#else
        die(1, "cannot read program file '%s': %s", cfg.prog_path, strerror(errno));
#endif
    }
    load_seconds = now_seconds() - t_load0;
    cfg.prog_bytes = (uint64_t)blob.size;

    /* ---- 第一遍：统计 + 校验括号 ---- */
    t_parse0 = now_seconds();
    if (scan_program(blob.data, blob.size, cfg.fold, &pi) != 0) {
        report_bracket_error(&pi);
        blob_free(&blob);
        return 2;
    }

    if (cfg.check_only) {
        parse_seconds = now_seconds() - t_parse0;
        print_check(&cfg, &pi, blob.size);
        fprintf(stderr, "[bf_run] check: %llu bytes scanned in %.3f s (load %.3f s)\n",
                (unsigned long long)blob.size, parse_seconds, load_seconds);
        blob_free(&blob);
        return 0;
    }

    if (pi.n_ops > (size_t)INT32_MAX) {
        blob_free(&blob);
        die(1, "program too large: %llu folded ops (limit %lld)",
            (unsigned long long)pi.n_ops, (long long)INT32_MAX);
    }

    /* ---- 第二遍：发射操作 + 跳转表 ---- */
    if (pi.n_ops > 0) {
        ops = (Op *)xmalloc(pi.n_ops * sizeof(Op));
    }
    if (pi.max_depth > 0) {
        bstack = (int32_t *)xmalloc((size_t)pi.max_depth * sizeof(int32_t));
    }
    build_program(blob.data, blob.size, cfg.fold, ops, pi.n_ops, bstack);
    if (bstack != NULL) {
        free(bstack);
        bstack = NULL;
    }
    parse_seconds = now_seconds() - t_parse0;

    /* 程序正文已经不需要了：几百 MB 的映射立刻还给系统 */
    blob_free(&blob);

    /* ---- 准备输入输出 ---- */
    if (cfg.output_path != NULL) {
        outf = fopen(cfg.output_path, "wb");
        if (outf == NULL) {
            die(1, "cannot open output file '%s': %s", cfg.output_path,
                strerror(errno));
        }
    }
    if (cfg.input_path != NULL) {
        inf = fopen(cfg.input_path, "rb");
        if (inf == NULL) {
            if (outf != stdout) {
                fclose(outf);
            }
            die(1, "cannot open input file '%s': %s", cfg.input_path, strerror(errno));
        }
    }

    ob.f = outf;
    ob.buf = (unsigned char *)xmalloc(IO_BUF_SIZE);
    ob.len = 0;
    ob.total = 0;

    /* ---- 执行 ---- */
    exit_code = run_program(&cfg, ops, pi.n_ops, &tape, &ob, inf, &st);

    /* ---- 收尾：刷新输出 ---- */
    if (ob_flush(&ob) != 0 && exit_code == 0) {
        fprintf(stderr, "[bf_run] error: failed to flush output\n");
        exit_code = 1;
    }

    /* ---- 可选：dump 磁带 ---- */
    if (cfg.dump_path != NULL) {
        if (dump_tape(&tape, st.min_addr, st.max_addr, cfg.dump_path) != 0) {
            if (exit_code == 0) {
                exit_code = 1;
            }
        }
    }

    /* ---- 统计（永远写 stderr，绝不污染 stdout） ---- */
    print_stats(&cfg, &pi, &st, &tape, ob.total, parse_seconds, load_seconds);

    /* ---- 清理 ---- */
    free(ob.buf);
    free(tape.mem);
    free(ops);
    if (inf != stdin) {
        fclose(inf);
    }
    if (outf != stdout) {
        if (fclose(outf) != 0 && exit_code == 0) {
            fprintf(stderr, "[bf_run] error: failed to close output file\n");
            exit_code = 1;
        }
    }

    return exit_code;
}
