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
 * 加载就是一次 LZMA 解压：得到原始 BF 文本，之后走与 .bf 完全相同的路径。
 * 相比早先的 LZ4 版本，压缩产物从约 1.3% 降到约 0.2%；编码端是 Python
 * 标准库 lzma 流式写入，解码端是 7-Zip LZMA SDK。
 */

#define BFC_HEADER_SIZE 24
#define BFC_PROPS_OFFSET 16

typedef struct {
    unsigned char *data; /* LZMA 解压出的 BF 文本（由 bfc_open 分配） */
    size_t size;         /* 文本字节数 */
    size_t pos;          /* 当前读位置 */
    int bad;             /* 非 0 = 解析出错，见 err 字段 */
    const char *err;     /* 出错原因 */
} BfcReader;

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

/*
 * 初始化读取器：把整个数据段 LZMA 解压成 BF 文本。
 *
 * 成功返回 0；失败返回 -1（r->err 里给出原因）。
 * 成功时 r->data 指向一块**由本函数分配**的缓冲，由 bfc_close 释放。
 */
static int bfc_open(BfcReader *r, const unsigned char *data, size_t size)
{
    uint64_t want;
    unsigned char *text;
    SizeT dest_len, src_len;
    ELzmaStatus status;
    SRes res;

    memset(r, 0, sizeof(*r));
    if (!bfc_probe(data, size)) {
        r->err = "not a .bfc file (bad magic or unsupported version)";
        return -1;
    }
    want = bfc_u64le(data + 8);

    if (want > (uint64_t)SIZE_MAX) {
        r->err = "corrupt .bfc (declared size too large)";
        return -1;
    }

    /* 空程序是合法的：不需要解压，直接给一个 size=0 的读取器 */
    if (want == 0) {
        r->data = NULL;
        r->size = 0;
        return 0;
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
        r->err = "corrupt .bfc (LZMA decompression failed)";
        return -1;
    }

    r->data = text;
    r->size = (size_t)want;
    r->pos = 0;
    return 0;
}

/* 释放 bfc_open 分配的文本缓冲；可重复调用 */
static void bfc_close(BfcReader *r)
{
    if (r->data != NULL) {
        free(r->data);
        r->data = NULL;
    }
    r->size = 0;
    r->pos = 0;
}

/* 取下一个原始字节：返回 1 成功、0 到末尾、-1 出错 */
static int bfc_next(BfcReader *r, unsigned char *out)
{
    if (r->pos >= r->size) {
        return 0;
    }
    *out = r->data[r->pos++];
    return 1;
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
    uint8_t pad[3]; /* pad[0] = 可用短搬运循环，余下字节只为布局稳定 */
} Op;

/* ==========================================================================
 * 4. 第一遍：统计 + 括号校验
 * ========================================================================== */

/*
 * 程序源码的统一读取抽象。
 *
 * 未压缩的 .bf 是「整块内存 + 直接下标」，压缩的 .bfc 是「流式解码」。
 * 两者对上层是同一样东西：一个能顺序吐出原始字节的源。这样 scan_program
 * 与 build_program 的折叠/校验逻辑只写一份，两条路径绝不会出现语义分歧
 * —— 否则「同一程序压缩前后行为不同」这种 bug 极难查。
 *
 * 用函数指针而非宏：这里是冷路径（每字节一次），可读性比几个周期值钱。
 */
typedef struct Src Src;
struct Src {
    /* 取下一个字节；返回 1 成功、0 到末尾、-1 格式错误（.bfc 用） */
    int (*next)(Src *s, unsigned char *out);
    /* 出错原因（next 返回过 -1 时有效） */
    const char *err;
    /* 已读出的字节数（.bf 用来报括号出错的偏移） */
    size_t bytes_read;
    /* .bf 用：整块内存 */
    const unsigned char *data;
    size_t size;
    size_t pos;
    /* .bfc 用 */
    BfcReader bfc;
    int is_bfc;
};

/* .bf 的读取器：直接下标，末尾返回 0 */
static int src_next_plain(Src *s, unsigned char *out)
{
    if (s->pos >= s->size) {
        return 0;
    }
    *out = s->data[s->pos++];
    return 1;
}

/* .bfc 的读取器：转给流式解码器 */
static int src_next_bfc(Src *s, unsigned char *out)
{
    int rc = bfc_next(&s->bfc, out);
    if (rc < 0) {
        s->err = s->bfc.err;
    }
    return rc;
}

/* 初始化源码：自动识别是否 .bfc（按魔数） */
static void src_open(Src *s, const unsigned char *data, size_t size)
{
    memset(s, 0, sizeof(*s));
    if (bfc_probe(data, size)) {
        s->is_bfc = 1;
        s->next = src_next_bfc;
        if (bfc_open(&s->bfc, data, size) != 0) {
            s->err = s->bfc.err;
            s->next = NULL; /* 标记为不可用 */
        }
        return;
    }
    s->is_bfc = 0;
    s->next = src_next_plain;
    s->data = data;
    s->size = size;
    s->pos = 0;
}

/* 释放源码持有的资源（.bfc 的解压缓冲）；可重复调用 */
static void src_close(Src *s)
{
    if (s->is_bfc) {
        bfc_close(&s->bfc);
    }
    s->next = NULL;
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
 * 返回 0 表示正常；-1 表示括号不配对（ParseInfo 里已填好位置）；
 * -2 表示源码本身解析失败（.bfc 损坏），原因在 s->err。
 */
static int scan_program(Src *s, int fold, ParseInfo *pi)
{
    size_t n_cmd = 0;
    size_t n_ops = 0;
    int64_t depth = 0;
    int64_t max_depth = 0;
    unsigned char last = 0; /* 上一个已发射的可折叠字符；0 表示没有 */
    int64_t run_len = 0;    /* 当前 run 已合并的字符数 */
    size_t *stack = NULL;   /* 记录未匹配 '[' 的偏移，仅用于报错 */
    size_t stack_cap = 0;
    size_t stack_len = 0;
    int stack_ok = 1;       /* 栈分配失败后退化为「只数深度、不记位置」 */
    unsigned char c;
    int rc;

    memset(pi, 0, sizeof(*pi));

    if (s->next == NULL) {
        return -2; /* .bfc 头就打不开 */
    }

    while ((rc = s->next(s, &c)) > 0) {
        size_t i = s->bytes_read++; /* 本字节在解码流中的序号 */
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

    /* rc < 0 表示 .bfc 流在中间损坏，报给调用方而不是当成正常结束 */
    if (rc < 0) {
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
 * 源码需要重新读一遍（.bfc 会再解压一次），所以会在开头重新 src_open。
 */
/* Cold-path shape check for the short transfer-loop fast path. */
static int transfer_candidate(const Op *ip, size_t count)
{
    int64_t pos = 0;
    int dec_seen = 0;
    size_t j;

    if (count < 3 || count > 12 ||
        !((ip[1].op == OP_ADD && ip[1].v == -1) ||
          (ip[count - 2].op == OP_ADD && ip[count - 2].v == -1))) {
        return 0;
    }
    for (j = 1; j + 1 < count; ++j) {
        if (ip[j].op == OP_MOVE) {
            pos += ip[j].v;
        } else if (ip[j].op == OP_ADD && pos == 0) {
            if (ip[j].v != -1 || dec_seen) return 0;
            dec_seen = 1;
        } else if (ip[j].op != OP_ADD) {
            return 0;
        }
    }
    return dec_seen && pos == 0;
}

static void build_program(Src *s, int fold, Op *ops, size_t n_ops, int32_t *bstack,
                          uint32_t *op_len)
{
    size_t o = 0;           /* 已发射操作数 */
    size_t sp = 0;          /* 括号栈深度 */
    unsigned char last = 0; /* 上一个可折叠字符 */
    int64_t run_len = 0;    /* 当前 run 的长度 */
    unsigned char c;
    int rc;

    if (s->next == NULL) {
        die(1, "cannot read program source");
    }

    while ((rc = s->next(s, &c)) > 0) {
        if (c == '+' || c == '-' || c == '>' || c == '<') {
            int32_t d = (c == '+' || c == '>') ? 1 : -1;
            if (fold && last == c && o > 0 && run_len < (int64_t)INT32_MAX) {
                ops[o - 1].v += d; /* 折叠进上一个操作 */
                run_len++;
                if (op_len != NULL) {
                    op_len[o - 1]++; /* 该折叠操作代表的原始指令字符数 */
                }
            } else {
                ops[o].v = d;
                ops[o].op = (uint8_t)((c == '+' || c == '-') ? OP_ADD : OP_MOVE);
                ops[o].pad[0] = 0;
                if (op_len != NULL) {
                    op_len[o] = 1;
                }
                o++;
                last = c;
                run_len = 1;
            }
        } else if (c == '.') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_OUT;
            ops[o].pad[0] = 0;
            if (op_len != NULL) {
                op_len[o] = 1;
            }
            o++;
            last = 0;
            run_len = 0;
        } else if (c == ',') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_IN;
            ops[o].pad[0] = 0;
            if (op_len != NULL) {
                op_len[o] = 1;
            }
            o++;
            last = 0;
            run_len = 0;
        } else if (c == '[') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_JZ;
            ops[o].pad[0] = 0;
            if (op_len != NULL) {
                op_len[o] = 1;
            }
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
            ops[o].pad[0] = 0;
            if (op_len != NULL) {
                op_len[o] = 1;
            }
            ops[open].v = (int32_t)(o + 1);
            ops[open].pad[0] = (uint8_t)transfer_candidate(
                ops + open, (size_t)o + 1 - (size_t)open);
            o++;
            last = 0;
            run_len = 0;
        }
        /* 其它字符是注释，跳过 */
    }

    if (rc < 0) {
        die(1, "corrupt program stream: %s", s->err ? s->err : "unknown");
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
