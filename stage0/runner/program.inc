/* Program file loading, .bfc decoding, source iteration and BF lowering. */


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
 * 2. 压缩程序文件（.bfc）的解码
 * ========================================================================== */

/*
 * 格式见文件头第六节：整份 BF 文本直接过一遍 LZMA（7-Zip 的 LZMA1），
 * 没有中间编码层。
 *
 * 小程序一次性解压，大程序在两遍解析中分块解压。
 * 相比早先的 LZ4 版本，压缩产物从约 1.3% 降到约 0.2%；编码端是 Python
 * 标准库 lzma 流式写入，解码端是 7-Zip LZMA SDK。
 */

#define BFC_HEADER_SIZE 24
#define BFC_PROPS_OFFSET 16

/* 两遍解析使用同一份文本，或分别读取同一份压缩数据。 */
typedef struct {
    const unsigned char *data;
    size_t size;
    unsigned char *decoded;
    const unsigned char *packed;
    size_t packed_size;
} Src;

/* 判断一段字节是不是 .bfc（按魔数 + 版本，不看扩展名） */
static int bfc_probe(const unsigned char *data, size_t size)
{
    return size >= BFC_HEADER_SIZE && data[0] == 'B' && data[1] == 'F' &&
           data[2] == 'C' && data[3] == 0x04;
}

/* 从 8 字节小端读 u64 */
static uint64_t bfc_u64le(const unsigned char *p)
{
    uint64_t v = 0;
    int i;
    for (i = 7; i >= 0; i--) {
        v = (v << 8) | (uint64_t)p[i];
    }
    return v;
}

/* LZMA SDK 的分配器回调（只用于解码器内部的概率表） */
static void *bfc_lzma_alloc(ISzAllocPtr p, size_t n)
{
    (void)p;
    return malloc(n);
}

static void bfc_lzma_free(ISzAllocPtr p, void *addr)
{
    (void)p;
    free(addr);
}

static const ISzAlloc bfc_lzma_allocator = { bfc_lzma_alloc, bfc_lzma_free };

/* 调用方已按魔数和长度确认文件头。返回 NULL 表示成功。 */
static const char *bfc_decode(Src *src, const unsigned char *data, size_t size)
{
    uint64_t want;
    unsigned char *text;
    SizeT dest_len, src_len;
    ELzmaStatus status;
    SRes res;

    want = bfc_u64le(data + 8);

    if (want > (uint64_t)SIZE_MAX) {
        return "corrupt .bfc (declared size too large)";
    }

    /* 空程序是合法的：不需要解压，直接给一个 size=0 的读取器 */
    if (want == 0) {
        src->size = 0;
        return NULL;
    }

    if (want > UINT64_C(128) * 1024 * 1024) {
        src->packed = data;
        src->packed_size = size;
        src->size = (size_t)want;
        return NULL;
    }
    text = (unsigned char *)xmalloc((size_t)want);
    dest_len = (SizeT)want;
    src_len = (SizeT)(size - BFC_HEADER_SIZE);
    res = LzmaDecode(text, &dest_len,
                     data + BFC_HEADER_SIZE, &src_len,
                     data + BFC_PROPS_OFFSET, 5,
                     LZMA_FINISH_END, &status, &bfc_lzma_allocator);
    if (res != SZ_OK || dest_len != (SizeT)want ||
        (status != LZMA_STATUS_FINISHED_WITH_MARK &&
         status != LZMA_STATUS_MAYBE_FINISHED_WITHOUT_MARK)) {
        free(text);
        return "corrupt .bfc (LZMA decompression failed)";
    }

    src->data = src->decoded = text;
    src->size = (size_t)want;
    return NULL;
}

/* ==========================================================================
 * 3. 指令表示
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
    uint8_t kind;   /* JZ 的循环类型；线性循环体内与 aux 一起存预计算结果 */
    uint16_t aux;
} Op;

/* ==========================================================================
 * 4. 第一遍：统计 + 括号校验
 * ========================================================================== */

/* 在两遍解析中复用同一个游程读取器。注释可以出现在游程中间；
 * 只有碰到下一条不同的 BF 指令或达到 INT32_MAX 才结束当前操作。 */
static const unsigned char command[256] = {
    ['+'] = 1, ['-'] = 1, ['>'] = 1, ['<'] = 1,
    ['.'] = 1, [','] = 1, ['['] = 1, [']'] = 1
};

static inline int32_t read_run(const unsigned char *data, size_t size, size_t *pos,
                               unsigned char c, size_t count)
{
    size_t i = *pos;
    while (i < size && count < INT32_MAX) {
        if (data[i] != c) {
            if (command[data[i]]) break;
            ++i;
            continue;
        }
        ++i;
        ++count;
        /* 大段指针移动很常见。memcpy 允许未对齐加载，也不越过文件尾。 */
        const uint64_t repeated = UINT64_C(0x0101010101010101) * c;
        while (size - i >= 8 && count <= INT32_MAX - 8) {
            uint64_t word;
            memcpy(&word, data + i, sizeof(word));
            if (word != repeated) break;
            i += 8;
            count += 8;
        }
        while (i < size && data[i] == c && count < INT32_MAX) {
            ++i;
            ++count;
        }
    }
    *pos = i;
    return (int32_t)count;
}

/* Large compressed programs are parsed in two bounded-memory LZMA passes. */
typedef struct {
    const unsigned char *data;
    unsigned char *buf;
    size_t pos, end, base, size;
    size_t packed_pos;
    int error;
    CLzmaDec decoder;
} SrcReader;

static void reader_init(SrcReader *r, const Src *s)
{
    memset(r, 0, sizeof(*r));
    r->data = s->data;
    r->end = r->size = s->size;
    if (s->packed == NULL) return;
    r->packed_pos = BFC_HEADER_SIZE;
    r->end = 0;
    LzmaDec_Construct(&r->decoder);
    if (LzmaDec_Allocate(&r->decoder, s->packed + BFC_PROPS_OFFSET, 5,
                         &bfc_lzma_allocator) != SZ_OK) {
        r->error = 1;
        return;
    }
    LzmaDec_Init(&r->decoder);
    r->buf = (unsigned char *)xmalloc(1u << 20);
    r->data = r->buf;
}

static void reader_free(SrcReader *r, const Src *s)
{
    if (s->packed != NULL) LzmaDec_Free(&r->decoder, &bfc_lzma_allocator);
    free(r->buf);
}

static int reader_refill(SrcReader *r, const Src *s)
{
    SizeT available, dest, expected;
    ELzmaStatus status;
    int final;
    if (r->error || r->base + r->end == r->size) return 0;
    r->base += r->end;
    r->pos = r->end = 0;
    expected = r->size - r->base;
    final = expected <= (1u << 20);
    if (!final) expected = 1u << 20;
    dest = expected;
    available = s->packed_size - r->packed_pos;
    if (LzmaDec_DecodeToBuf(&r->decoder, r->buf, &dest, s->packed + r->packed_pos,
                            &available, final ? LZMA_FINISH_END : LZMA_FINISH_ANY,
                            &status) != SZ_OK || dest != expected ||
        (final && status != LZMA_STATUS_FINISHED_WITH_MARK &&
         status != LZMA_STATUS_MAYBE_FINISHED_WITHOUT_MARK)) {
        r->error = 1;
        return 0;
    }
    r->packed_pos += available;
    r->end = dest;
    return 1;
}

static inline int reader_ready(SrcReader *r, const Src *s)
{
    return r->pos < r->end || (s->packed != NULL && reader_refill(r, s));
}

static int32_t reader_run(SrcReader *r, const Src *s, unsigned char c)
{
    int32_t count = 1;
    do {
        count = read_run(r->data, r->end, &r->pos, c, count);
        if (r->pos < r->end || count == INT32_MAX) break;
    } while (s->packed != NULL && reader_refill(r, s));
    return count;
}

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
 * 扫描整个程序，统计指令数 / 折叠后操作数 / 括号深度并校验配对。
 *
 * 折叠规则与第二遍（build_program）必须严格一致，否则分配尺寸会错：
 *   - 只有**相邻且字符相同**的 + - > < 才合并；
 *   - 非指令字符不打断 run（等价于「先剔除注释再折叠」）；
 *   - 单个 run 长度达到 INT32_MAX 时另起一个操作（步数仍然正确）。
 *
 * 返回 0 表示正常；-1 表示括号不配对（ParseInfo 里已填好位置）。
 */
static int scan_program(const Src *s, int fold, ParseInfo *pi)
{
    size_t n_cmd = 0;
    size_t n_ops = 0;
    int64_t depth = 0;
    int64_t max_depth = 0;
    size_t *stack = NULL;   /* 记录未匹配 '[' 的偏移，仅用于报错 */
    size_t stack_cap = 0;
    size_t stack_len = 0;
    int stack_ok = 1;       /* 栈分配失败后退化为「只数深度、不记位置」 */
    SrcReader reader;

    memset(pi, 0, sizeof(*pi));
    reader_init(&reader, s);
    while (reader_ready(&reader, s)) {
        size_t i = reader.base + reader.pos;
        unsigned char c = reader.data[reader.pos++];
        switch (c) {
        case '+':
        case '-':
        case '>':
        case '<':
            n_cmd += fold ? reader_run(&reader, s, c) : 1;
            n_ops++;
            break;

        case '.':
        case ',':
        case '[':
        case ']':
            n_cmd++;
            n_ops++;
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
                    reader_free(&reader, s);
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
    reader_free(&reader, s);
    if (reader.error) {
        free(stack);
        return -2;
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
 * 5. 第二遍：发射折叠后的操作 + 填跳转表
 * ========================================================================== */

enum {
    LOOP_NORMAL, LOOP_CLEAR, LOOP_LINEAR, LOOP_EVEN, LOOP_WIDE, LOOP_IF_CLEAR, LOOP_SCAN,
    LOOP_CACHED, LOOP_UNCACHED, LOOP_WALK, LOOP_UNCLASSIFIED
};

/* 线性循环只含移动和加减，结束时回到起点。若起点每轮增量 d 为奇数，
 * 从 x 出发恰好执行 (-x / d) mod 256 轮。逆元从模 2 开始，每次翻倍精度。 */
static unsigned char iteration_factor(unsigned d)
{
    unsigned inv = 1;
    for (int i = 0; i < 3; ++i) inv *= 2u - d * inv;
    return (unsigned char)(0u - inv);
}

/* 只占用原操作的空闲字节，保留 op/v 供限步回退、快照和热力图使用。
 * [ 的 aux = 每轮步数（含 ]）；后两个槽存左右跨度、轮数系数（偶数时存增量）和目标数；
 * 再往后每个槽存一项 (相对最左端的偏移, 每轮增量)。每个目标至少对应
 * 一个 ADD，有目标时还至少有两次移动，加上括号共多出四个槽。 */
static void classify_loop(Op *ip, size_t count)
{
    int64_t pos = 0, low = 0, high = 0;
    uint64_t cost = 1;
    unsigned delta = 0;
    size_t targets = 0;
    if (count == 3 && ip[1].op == OP_ADD && ip[1].v == -1) {
        ip->kind = LOOP_CLEAR;
        ip->aux = 2;
        return;
    }
    if (count == 3 && ip[1].op == OP_MOVE) {
        ip->kind = LOOP_SCAN;
        return;
    }
    /* [[-]>[-]<]：条件成立时清除自身和另一格，外层只执行一轮。 */
    if (count == 10 && ip[1].op == OP_JZ && ip[1].kind == LOOP_CLEAR &&
        ip[4].op == OP_MOVE && ip[5].op == OP_JZ && ip[5].kind == LOOP_CLEAR &&
        ip[8].op == OP_MOVE && ip[8].v == -ip[4].v) {
        ip->kind = LOOP_IF_CLEAR;
        return;
    }
    for (size_t j = 1; j + 1 < count; ++j) {
        int64_t v = ip[j].v;
        if (ip[j].op == OP_MOVE) {
            pos += v;
            if (pos < low) low = pos;
            if (pos > high) high = pos;
        } else if (ip[j].op == OP_ADD) {
            if (pos == 0) delta += (unsigned)v;
            else ++targets;
        } else {
            return;
        }
        cost += (uint64_t)(v < 0 ? -v : v);
    }
    if (pos != 0 || count < 3) return;
    if (cost > UINT16_MAX || targets > UINT8_MAX) {
        if (delta & 1) {
            ip->kind = LOOP_WIDE;
            ip[1].kind = iteration_factor(delta);
        }
        return;
    }
    ip->kind = (delta & 1) ? LOOP_LINEAR : LOOP_EVEN;
    ip[1].kind = (delta & 1) ? iteration_factor(delta) : (uint8_t)delta;
    ip->aux = (uint16_t)cost;
    ip[1].aux = (uint16_t)-low;
    ip[2].aux = (uint16_t)high;
    ip[2].kind = (uint8_t)targets;
    size_t dest = 3;
    for (size_t j = 1; j + 1 < count; ++j) {
        if (ip[j].op == OP_MOVE) {
            pos += ip[j].v;
        } else if (pos != 0) {
            ip[dest].kind = (uint8_t)ip[j].v;
            ip[dest].aux = (uint16_t)(pos - low);
            ++dest;
        }
    }
}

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
static void build_program(const Src *s, int fold, Op *ops, size_t n_ops,
                          int32_t *bstack, uint32_t *op_len)
{
    size_t o = 0;
    size_t sp = 0;
    SrcReader reader;
    reader_init(&reader, s);
    while (reader_ready(&reader, s)) {
        unsigned char c = reader.data[reader.pos++];
        int32_t len = 1;
        Op op = {0};
        switch (c) {
        case '+':
        case '-':
        case '>':
        case '<':
            if (fold) len = reader_run(&reader, s, c);
            op.v = (c == '+' || c == '>') ? len : -len;
            op.op = (c == '+' || c == '-') ? OP_ADD : OP_MOVE;
            break;
        case '.':
            op.op = OP_OUT;
            break;
        case ',':
            op.op = OP_IN;
            break;
        case '[':
            op.op = OP_JZ;
            bstack[sp++] = (int32_t)o;
            break;
        case ']': {
            int32_t open = bstack[--sp];
            op.v = open + 1;
            op.op = OP_JNZ;
            ops[open].v = (int32_t)(o + 1);
            break;
        }
        default:
            continue;
        }
        if (op_len != NULL) op_len[o] = (uint32_t)len;
        ops[o++] = op;
        if (fold && op.op == OP_JNZ) {
            size_t open = (size_t)op.v - 1;
            classify_loop(ops + open, o - open);
        }
    }
    reader_free(&reader, s);
    if (reader.error) die(2, "corrupt .bfc stream during program build");

    /* 自检：两遍的折叠规则必须给出完全一致的尺寸，否则内存已经越界了 */
    if (o != n_ops) {
        die(1, "internal error: emitted %llu ops, expected %llu",
            (unsigned long long)o, (unsigned long long)n_ops);
    }
    if (sp != 0) {
        die(2, "internal error: bracket stack not empty after build");
    }
}

/* The fast path for large uncompressed sources emits and validates in one
 * pass. Capacity is only an estimate; bracket positions are indices so an
 * expanding operation array cannot invalidate them. */
static int build_program_single_pass(const Src *s, Op **out, ParseInfo *pi)
{
    typedef struct { int32_t op; size_t byte; } Open;
    size_t cap = s->size / 4 + 1, used = 0, pos = 0;
    size_t depth = 0, stack_cap = 0;
    Open *stack = NULL;
    if (cap > INT32_MAX) cap = INT32_MAX;
    if (cap > SIZE_MAX / sizeof(Op)) die(1, "program too large");
    Op *ops = (Op *)xmalloc(cap * sizeof(*ops));
    memset(pi, 0, sizeof(*pi));
    while (pos < s->size) {
        size_t byte = pos;
        unsigned char c = s->data[pos++];
        if (!command[c]) continue;
        int32_t len = 1;
        if (c == '+' || c == '-' || c == '>' || c == '<')
            len = read_run(s->data, s->size, &pos, c, 1);
        if (used == INT32_MAX) die(1, "program too large: more than INT32_MAX operations");
        if (used == cap) {
            size_t next = cap > INT32_MAX / 2 ? INT32_MAX : cap * 2;
            if (next > SIZE_MAX / sizeof(*ops)) die(1, "program too large");
            Op *grown = (Op *)realloc(ops, next * sizeof(*ops));
            if (grown == NULL) die(1, "out of memory growing program");
            ops = grown;
            cap = next;
        }
        Op op = {0};
        pi->n_cmd += (size_t)len;
        switch (c) {
        case '+': case '-': case '>': case '<':
            op.op = (c == '+' || c == '-') ? OP_ADD : OP_MOVE;
            op.v = (c == '+' || c == '>') ? len : -len;
            break;
        case '.': op.op = OP_OUT; break;
        case ',': op.op = OP_IN; break;
        case '[':
            if (depth == stack_cap) {
                size_t next = stack_cap ? stack_cap * 2 : 256;
                if (next <= stack_cap || next > SIZE_MAX / sizeof(*stack))
                    die(1, "bracket stack too large");
                Open *grown = (Open *)realloc(stack, next * sizeof(*stack));
                if (grown == NULL) die(1, "out of memory growing bracket stack");
                stack = grown;
                stack_cap = next;
            }
            stack[depth].op = (int32_t)used;
            stack[depth++].byte = byte;
            if ((int64_t)depth > pi->max_depth) pi->max_depth = (int64_t)depth;
            op.op = OP_JZ;
            op.kind = LOOP_UNCLASSIFIED;
            break;
        case ']':
            if (!depth) {
                pi->err_ch = c; pi->err_pos = byte; pi->err_cmd = pi->n_cmd - 1;
                pi->err_known = 1; pi->n_ops = used + 1;
                free(stack); free(ops);
                return -1;
            }
            op.op = OP_JNZ;
            op.v = stack[--depth].op + 1;
            ops[op.v - 1].v = (int32_t)(used + 1);
            break;
        }
        ops[used++] = op;
        if (op.op == OP_JNZ) {
            size_t open = (size_t)op.v - 1;
            size_t count = used - open;
            if (count <= 16) {
                ops[open].kind = LOOP_NORMAL;
                classify_loop(ops + open, count);
            }
        }
    }
    pi->n_ops = used;
    if (depth) {
        pi->err_ch = '['; pi->err_known = 1; pi->err_cmd = (size_t)-1;
        pi->err_pos = stack[depth - 1].byte;
        free(stack); free(ops);
        return -1;
    }
    free(stack);
    pi->balanced = 1;
    *out = ops;
    return 0;
}
