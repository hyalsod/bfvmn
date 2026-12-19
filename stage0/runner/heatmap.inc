/* ========================================================================== 
 * 9b. 热力图（--heatmap-code / --heatmap-mem / --heatmap-ptr）
 * ==========================================================================
 *
 * 三项可选统计，只在命令行显式要求时才分配计数数组、才在热循环里记数：
 *
 *   code（执行次数）
 *     统计每一条**原始 BF 指令字符**被执行的次数。折叠只改变派发粒度：
 *     一个折叠操作（例如 `+++`）整体执行一次，代表其中每个字符各执行一次，
 *     所以 op_exec[pc]++ 后再按各折叠操作代表的原始字符数展开，得到的逐字符
 *     计数与 --no-fold 完全一致。每步/每个 --max-steps 等口径同前。
 *
 *   mem（内存访问次数）
 *     统计每个磁带地址被「访问」的次数：以当前单元为操作数的指令字符
 *     `+ - . , [ ]` 每执行一个字符记 1 次（`>` `<` 只是移动指针不计）。
 *     折叠游程 `+`×N 记 N 次，同样与 --no-fold 一致。
 *
 *   ptr（内存指针热力）
 *     统计每一步执行**之后**数据指针所在的地址：每个原始指令字符记 1 步
 *     （移动指令记在目的地，非移动指令记在当前地址）。折叠的移动 `>`×N
 *     等价于依次落到 N 个相邻目的地址各 1 次，用差分数组做一次区间加，
 *     所以仍是 O(1) 且与 --no-fold 逐位一致。
 *
 * 计数数组按「已覆盖地址区间」几何增长，与磁带一样双向可扩；移动步的区间加
 * 写在 pdiff（长度 cap+1，最后一个槽是差分哨兵），收尾时前缀和并入 ptr。
 *
 * 图像输出：24 位 BMP，网格按行主序回绕（每行 --heatmap-width 格，默认 256），
 * 颜色映射用 log(计数+1) 归一化到 0..1024 后查暖色渐变表：0 为纯黑，越大越亮
 * （黑 -> 紫 -> 品红 -> 红 -> 橙 -> 近白）。整幅图只用整数运算，不依赖 libm。
 * --heatmap-data FILE 另写原始计数 TSV（只含已启用的节），方便精确分析/测试。
 */

typedef struct {
    int want_code;
    int want_mem;
    int want_ptr;
    uint64_t *op_exec; /* [n_ops] 每个折叠操作的执行次数 */
    uint32_t *op_len;  /* [n_ops] 每个折叠操作代表的原始指令字符数 */
    size_t n_ops;
    uint64_t *acc;     /* 地址 [lo, lo+cap) 的内存访问次数 */
    uint64_t *ptr;     /* 地址 [lo, lo+cap) 的指针驻留步数（非移动步） */
    uint64_t *pdiff;   /* 移动步区间加的差分数组，长度 cap+1（含哨兵） */
    int64_t lo;        /* 计数数组覆盖的首地址 */
    size_t cap;        /* 计数数组覆盖的地址数 */
} Heat;

/* 打印内存不足并返回 -1；成功扩展后返回 0 */
static int heat_grow(Heat *h, int64_t addr)
{
    int64_t old_lo;
    int64_t old_hi;
    int64_t need_lo;
    int64_t need_hi;
    int64_t span;
    int64_t new_lo;
    size_t newcap;
    uint64_t *nacc = NULL;
    uint64_t *nptr = NULL;
    uint64_t *npd = NULL;

    if (h->cap != 0) {
        if (addr >= h->lo && addr < h->lo + (int64_t)h->cap) {
            return 0; /* 已覆盖 */
        }
        old_lo = h->lo;
        old_hi = h->lo + (int64_t)h->cap;
        need_lo = (addr < old_lo) ? addr : old_lo;
        need_hi = (addr + 1 > old_hi) ? (addr + 1) : old_hi;
    } else {
        old_lo = 0;
        old_hi = 0;
        /* 首次分配把地址 0 包进来，方便初始指针在 0 就记数 */
        need_lo = (addr < 0) ? addr : 0;
        need_hi = (addr + 1 > 1) ? (addr + 1) : 1;
    }
    span = need_hi - need_lo;
    if (span <= 0 || need_lo > need_hi) {
        fprintf(stderr, "[bf_run] error: heatmap address span overflow\n");
        return -1;
    }

    if (h->cap == 0) {
        newcap = 4096;
        while ((int64_t)newcap < span) {
            if (newcap > ((size_t)-1) / 2) {
                fprintf(stderr, "[bf_run] error: heatmap address span too large\n");
                return -1;
            }
            newcap *= 2;
        }
        new_lo = need_lo;
    } else {
        newcap = h->cap;
        while ((int64_t)newcap < span) {
            if (newcap > ((size_t)-1) / 2) {
                fprintf(stderr, "[bf_run] error: heatmap address span too large\n");
                return -1;
            }
            newcap *= 2;
        }
        new_lo = old_lo - ((int64_t)newcap - (int64_t)h->cap) / 2;
        if (new_lo > need_lo) {
            new_lo = need_lo;
        }
        if (new_lo < need_hi - (int64_t)newcap) {
            new_lo = need_hi - (int64_t)newcap;
        }
    }
    if (newcap > ((size_t)-1) / sizeof(uint64_t) - 1) {
        fprintf(stderr, "[bf_run] error: heatmap too large (%llu addresses)\n",
                (unsigned long long)newcap);
        return -1;
    }

    if (h->want_mem) {
        nacc = (uint64_t *)calloc(newcap + 1, sizeof(uint64_t));
        if (nacc == NULL) {
            fprintf(stderr, "[bf_run] error: out of memory (heatmap %llu addresses)\n",
                    (unsigned long long)newcap);
            return -1;
        }
    }
    if (h->want_ptr) {
        nptr = (uint64_t *)calloc(newcap + 1, sizeof(uint64_t));
        npd = (uint64_t *)calloc(newcap + 1, sizeof(uint64_t));
        if (nptr == NULL || npd == NULL) {
            fprintf(stderr, "[bf_run] error: out of memory (heatmap %llu addresses)\n",
                    (unsigned long long)newcap);
            free(nacc);
            free(nptr);
            free(npd);
            return -1;
        }
    }

    if (h->cap != 0) {
        size_t shift = (size_t)(old_lo - new_lo);
        size_t oldn = h->cap + 1; /* 含差分哨兵 */
        /* 哨兵代表 old_hi 处的「区间结束」差分，扩张后要搬到新下标，否则
           新长出来的右侧地址会被错误地继续加 1 */
        if (nacc != NULL) {
            memcpy(nacc + shift, h->acc, oldn * sizeof(uint64_t));
        }
        if (nptr != NULL) {
            memcpy(nptr + shift, h->ptr, oldn * sizeof(uint64_t));
            memcpy(npd + shift, h->pdiff, oldn * sizeof(uint64_t));
        }
    }
    free(h->acc);
    free(h->ptr);
    free(h->pdiff);
    h->acc = nacc;
    h->ptr = nptr;
    h->pdiff = npd;
    h->lo = new_lo;
    h->cap = newcap;
    return 0;
}

#define HEAT_TRANSFER_BODY(DO_OP, DO_ACC, DO_PTR)                                  \
    do {                                                                          \
        for (j = 1; j + 1 < count; j++) {                                         \
            const Op *op = &ip[j];                                                \
            int32_t v = op->v;                                                    \
            if (DO_OP) {                                                          \
                op_exec[pc + j] += n;                                             \
            }                                                                     \
            if (op->op == OP_MOVE) {                                              \
                if (DO_PTR && v != 0) {                                           \
                    int64_t l = a + ((v > 0) ? (pos + 1) : (pos + v));            \
                    int64_t r = a + ((v > 0) ? (pos + v) : (pos - 1));            \
                    /* 每轮 |v| 步落在 [l, r] 每个地址上，重复 n 轮 */            \
                    pdiff[(size_t)(l - lo)] += n;                                 \
                    pdiff[(size_t)(r + 1 - lo)] -= n;                             \
                }                                                                 \
                pos += (int64_t)v;                                                \
            } else {                                                              \
                uint64_t chars =                                                  \
                    (v < 0) ? (uint64_t)(-(int64_t)v) : (uint64_t)v;              \
                size_t at = (size_t)(a + pos - lo);                               \
                if (DO_ACC) {                                                     \
                    acc[at] += n * chars;                                         \
                }                                                                 \
                if (DO_PTR) {                                                     \
                    ptr[at] += n * chars;                                         \
                }                                                                 \
            }                                                                     \
        }                                                                         \
        if (DO_OP) {                                                              \
            op_exec[pc + count - 1] += n;                                         \
        }                                                                         \
        if (DO_ACC) {                                                             \
            acc[base] += n; /* 每轮 ']' 读当前单元 */                             \
        }                                                                         \
        if (DO_PTR) {                                                             \
            ptr[base] += n; /* 每轮 ']' 后指针在 a */                             \
        }                                                                         \
    } while (0)

/*
 * transfer_loop 把形如 `[-<+>]` 的短循环按 cell 值 n 一次算完（初始 cell>1，
 * 循环体只含移动与加常数）。这里把这次折叠执行等价地展开成热力图计数，
 * 保持与逐操作执行（包括 --no-fold）逐位一致：
 *
 *   - `[` 只执行 1 次（bracket 判定）；循环体与 `]` 各执行 n 次；
 *   - 代码热力：该区间每个折叠操作 op_exec += n（`[` 为 +1）；
 *   - 内存访问：`[` 记 1 次；每个 ADD 操作在其相对地址记 n*|v| 次；
 *     `]` 在当前（循环首）地址记 n 次；
 *   - 指针驻留：`[` 记 1 步；ADD 每字符在所在地址记 n*|v| 步；MOVE 的
 *     每字符在目的地址记 n 步（连续区间，差分数组 +n）；`]` 记 n 步。
 *
 * transfer_loop 已保证相对位置 pos 始终在 [amin-a, amax-a] 内且回到 0，
 * 所以这里所有地址都已被计数数组覆盖，不需要扩容。
 */
static void heat_note_transfer(Heat *h, const Op *ip, size_t pc, size_t count,
                               int64_t a, uint64_t n)
{
    size_t j;
    int64_t pos = 0;
    uint64_t *op_exec;
    uint64_t *acc;
    uint64_t *ptr;
    uint64_t *pdiff;
    int64_t lo;
    size_t base;

    if (h == NULL) {
        return;
    }
    /* 拷到局部变量：写计数数组可能被编译器认为改写 h 的字段，避免反复重载 */
    op_exec = h->op_exec;
    acc = h->acc;
    ptr = h->ptr;
    pdiff = h->pdiff;
    lo = h->lo;

    if (op_exec != NULL) {
        op_exec[pc]++; /* '[' 的初次判定 */
    }
    if (acc == NULL && ptr == NULL) {
        if (op_exec != NULL) {
            for (j = 1; j < count; j++) {
                op_exec[pc + j] += n; /* 循环体 + ']' */
            }
        }
        return;
    }

    base = (size_t)(a - lo);
    if (acc != NULL) {
        acc[base] += 1; /* '[' 读当前单元 */
    }
    if (ptr != NULL) {
        ptr[base] += 1; /* '[' 这一步后指针在 a */
    }

    /*
     * 按启用的统计组合分派到无判空循环：宏参数是 0/1 字面量，编译器会
     * 把未启用项的 if 整体折叠掉。--heatmap（三项全开）走第一支；单独
     * 开 mem 或 ptr 也不会因为在循环里反复判空而变慢。
     */
    pos = 0;
    if (op_exec != NULL && acc != NULL && ptr != NULL) {
        HEAT_TRANSFER_BODY(1, 1, 1);
    } else if (acc != NULL && ptr != NULL) {
        HEAT_TRANSFER_BODY(0, 1, 1);
    } else if (op_exec != NULL && acc != NULL) {
        HEAT_TRANSFER_BODY(1, 1, 0);
    } else if (op_exec != NULL && ptr != NULL) {
        HEAT_TRANSFER_BODY(1, 0, 1);
    } else if (acc != NULL) {
        HEAT_TRANSFER_BODY(0, 1, 0);
    } else {
        HEAT_TRANSFER_BODY(0, 0, 1);
    }
}
#undef HEAT_TRANSFER_BODY

/* 把移动步的差分数组前缀和并入 ptr（原地改写，幂等由 pdiff 释放保证） */
static void heat_finalize(Heat *h)
{
    size_t i;
    uint64_t run = 0;

    if (h == NULL || h->pdiff == NULL) {
        return;
    }
    for (i = 0; i < h->cap; i++) {
        run += h->pdiff[i];
        h->ptr[i] += run;
    }
    free(h->pdiff);
    h->pdiff = NULL;
}

/* log2(v+1) 的 Q16 定点近似（整数运算，避免引入 libm） */
static uint32_t heat_log_q16(uint64_t v)
{
    uint64_t x;
    uint64_t base;
    uint64_t frac;
    uint32_t e = 0;

    if (v == 0) {
        return 0;
    }
    if (v == UINT64_MAX) {
        return (uint32_t)64 << 16;
    }
    x = v + 1;
    while (x >>= 1) {
        e++;
    }
    base = (uint64_t)1 << e;
    if (e >= 16) {
        frac = ((v + 1 - base) >> (e - 16)) & 0xFFFFu;
    } else {
        frac = ((v + 1 - base) << (16 - e)) & 0xFFFFu;
    }
    return (e << 16) | (uint32_t)frac;
}

/* 计数 v 归一化到 0..1024 的强度（0 恒为 0，最大值恒为 1024） */
static uint32_t heat_intensity(uint64_t v, uint64_t vmax)
{
    uint32_t lv;
    uint32_t lm;

    if (v == 0 || vmax == 0) {
        return 0;
    }
    lv = heat_log_q16(v);
    lm = heat_log_q16(vmax);
    if (lm == 0 || lv >= lm) {
        return 1024;
    }
    return (uint32_t)(((uint64_t)lv * 1024u + lm / 2) / lm);
}

/* 暖色渐变：t=0 黑，t=1024 近白 */
static void heat_color(uint32_t t, unsigned char *r, unsigned char *g,
                       unsigned char *b)
{
    static const int stops[6] = {0, 205, 410, 614, 819, 1024};
    static const int cr[6] = {0, 48, 158, 230, 255, 255};
    static const int cg[6] = {0, 10, 10, 60, 178, 255};
    static const int cb[6] = {0, 110, 150, 30, 0, 225};
    int i;

    if (t > 1024) {
        t = 1024;
    }
    for (i = 0; i < 5; i++) {
        if ((int)t <= stops[i + 1]) {
            int span = stops[i + 1] - stops[i];
            int d = (int)t - stops[i];
            *r = (unsigned char)(cr[i] + (cr[i + 1] - cr[i]) * d / span);
            *g = (unsigned char)(cg[i] + (cg[i + 1] - cg[i]) * d / span);
            *b = (unsigned char)(cb[i] + (cb[i + 1] - cb[i]) * d / span);
            return;
        }
    }
    *r = (unsigned char)cr[5];
    *g = (unsigned char)cg[5];
    *b = (unsigned char)cb[5];
}

/* ceil(sqrt(n)) 的整数版本：自动选每行格数，使 n 个格子排成大概正方形 */
static size_t heat_auto_cols(size_t n)
{
    size_t x;
    size_t y;

    if (n <= 1) {
        return 1;
    }
    /* 牛顿法求 floor(sqrt(n)) */
    x = n;
    y = (x + 1) / 2;
    while (y < x) {
        x = y;
        y = (x + n / x) / 2;
    }
    if ((uint64_t)x * (uint64_t)x < (uint64_t)n) {
        x++;
    }
    return x;
}

/* cols == 0 表示未指定 --heatmap-width：按 n 自动取近似正方形宽度 */
static size_t heat_effective_cols(size_t n, size_t cols)
{
    return (cols != 0) ? cols : heat_auto_cols(n);
}

/* 校验热力图尺寸，避免 BMP 头 32 位文件大小溢出 */
static int heat_check_dims(const char *path, const char *what, size_t n,
                           size_t cols, size_t *out_rows, size_t *out_row_bytes)
{
    size_t rows;
    size_t row_bytes;
    uint64_t total;

    if (cols == 0) {
        fprintf(stderr, "[bf_run] error: invalid heatmap width 0\n");
        return -1;
    }
    rows = (n == 0) ? 1 : (n + cols - 1) / cols;
    row_bytes = (cols * 3 + 3) & ~(size_t)3;
    if (cols > (size_t)INT_MAX || rows > (size_t)INT_MAX) {
        fprintf(stderr, "[bf_run] error: %s heatmap %s too large (%llu cells)\n",
                what, path, (unsigned long long)n);
        return -1;
    }
    total = (uint64_t)row_bytes * (uint64_t)rows + 54u;
    if (total > 0xFFFFFFFFu) {
        fprintf(stderr,
                "[bf_run] error: %s heatmap %s exceeds 24-bit BMP size limit "
                "(%llu cells; reduce --heatmap-width or data size)\n",
                what, path, (unsigned long long)n);
        return -1;
    }
    *out_rows = rows;
    *out_row_bytes = row_bytes;
    return 0;
}

/* 写一格像素：三个字节依次是 BMP 的 B、G、R */
static void heat_put_pixel(unsigned char *row, size_t col, uint64_t v,
                           uint64_t vmax)
{
    uint32_t t = heat_intensity(v, vmax);
    unsigned char r;
    unsigned char g;
    unsigned char b;
    heat_color(t, &r, &g, &b);
    row[col * 3 + 0] = b;
    row[col * 3 + 1] = g;
    row[col * 3 + 2] = r;
}

/* 把一段计数数组（n 个格）按 cols 列回绕写成 24 位 BMP */
static int heatmap_write_bmp_cells(const char *path, const char *what,
                                   const uint64_t *cells, size_t n, size_t cols)
{
    size_t rows;
    size_t row_bytes;
    uint64_t vmax = 0;
    size_t i;
    unsigned char *row;
    FILE *f;
    size_t r;

    cols = heat_effective_cols(n, cols);
    for (i = 0; i < n; i++) {
        if (cells[i] > vmax) {
            vmax = cells[i];
        }
    }
    if (heat_check_dims(path, what, n, cols, &rows, &row_bytes) != 0) {
        return -1;
    }
    f = fopen(path, "wb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create %s heatmap '%s': %s\n", what,
                path, strerror(errno));
        return -1;
    }
    if (bmp_write_header(f, (int)cols, (int)rows) != 0) {
        fprintf(stderr, "[bf_run] error: cannot write BMP header to '%s'\n", path);
        fclose(f);
        return -1;
    }
    row = (unsigned char *)xmalloc(row_bytes);
    for (r = rows; r-- > 0;) { /* BMP 自底向上 */
        size_t base = r * cols;
        size_t c;
        memset(row, 0, row_bytes);
        for (c = 0; c < cols; c++) {
            size_t idx = base + c;
            heat_put_pixel(row, c, idx < n ? cells[idx] : 0, vmax);
        }
        if (fwrite(row, 1, row_bytes, f) != row_bytes) {
            fprintf(stderr, "[bf_run] error: cannot write BMP pixels to '%s'\n",
                    path);
            free(row);
            fclose(f);
            return -1;
        }
    }
    free(row);
    if (fclose(f) != 0) {
        fprintf(stderr, "[bf_run] error: cannot close heatmap file '%s'\n", path);
        return -1;
    }
    return 0;
}

/*
 * 代码热力图：按折叠操作数组**反向流式**遍历原始指令字符，O(1) 额外内存。
 * 每个操作代表 op_len[k] 个相邻命令字符，值都是 op_exec[k]；从最后一行
 * （对应命令流末尾）往前填，正好符合 BMP 自底向上的存储顺序。
 */
static int heatmap_write_bmp_code(const char *path, const Heat *h, size_t n_cmd,
                                  size_t cols)
{
    size_t rows;
    size_t row_bytes;
    uint64_t vmax = 0;
    size_t k;
    size_t i;
    uint64_t rem = 0;
    uint64_t cur = 0;
    unsigned char *row;
    FILE *f;
    size_t r;

    cols = heat_effective_cols(n_cmd, cols);
    for (i = 0; i < h->n_ops; i++) {
        if (h->op_exec[i] > vmax) {
            vmax = h->op_exec[i];
        }
    }
    if (heat_check_dims(path, "code", n_cmd, cols, &rows, &row_bytes) != 0) {
        return -1;
    }
    f = fopen(path, "wb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create code heatmap '%s': %s\n",
                path, strerror(errno));
        return -1;
    }
    if (bmp_write_header(f, (int)cols, (int)rows) != 0) {
        fprintf(stderr, "[bf_run] error: cannot write BMP header to '%s'\n", path);
        fclose(f);
        return -1;
    }
    row = (unsigned char *)xmalloc(row_bytes);
    k = h->n_ops;
    for (r = rows; r-- > 0;) {
        size_t start = r * cols;
        size_t valid = 0;
        size_t p;
        if (start < n_cmd) {
            valid = n_cmd - start;
            if (valid > cols) {
                valid = cols;
            }
        }
        memset(row, 0, row_bytes);
        for (p = valid; p-- > 0;) {
            while (rem == 0) {
                if (k == 0) {
                    fprintf(stderr,
                            "[bf_run] error: internal code heatmap length mismatch\n");
                    free(row);
                    fclose(f);
                    return -1;
                }
                k--;
                cur = h->op_exec[k];
                rem = h->op_len[k];
            }
            rem--;
            heat_put_pixel(row, p, cur, vmax);
        }
        if (fwrite(row, 1, row_bytes, f) != row_bytes) {
            fprintf(stderr, "[bf_run] error: cannot write BMP pixels to '%s'\n",
                    path);
            free(row);
            fclose(f);
            return -1;
        }
    }
    free(row);
    if (fclose(f) != 0) {
        fprintf(stderr, "[bf_run] error: cannot close heatmap file '%s'\n", path);
        return -1;
    }
    return 0;
}

/* 写原始计数 TSV（只写已启用的节）；返回 0 成功，-1 失败 */
static int heat_write_data(const char *path, const Heat *h, int64_t amin,
                           int64_t amax)
{
    FILE *f;
    size_t i;
    size_t idx;

    f = fopen(path, "wb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create heatmap data '%s': %s\n", path,
                strerror(errno));
        return -1;
    }
    if (h->want_code) {
        fprintf(f, "#code\tindex\texec\n");
        idx = 0;
        for (i = 0; i < h->n_ops; i++) {
            uint32_t j;
            for (j = 0; j < h->op_len[i]; j++) {
                if (fprintf(f, "%llu\t%llu\n", (unsigned long long)idx++,
                            (unsigned long long)h->op_exec[i]) < 0) {
                    goto io_fail;
                }
            }
        }
    }
    if (h->want_mem && h->acc != NULL) {
        fprintf(f, "#memory\taddr\taccesses\n");
        for (i = 0; i < (size_t)(amax - amin + 1); i++) {
            int64_t addr = amin + (int64_t)i;
            size_t at = (size_t)(addr - h->lo);
            if (fprintf(f, "%lld\t%llu\n", (long long)addr,
                        (unsigned long long)h->acc[at]) < 0) {
                goto io_fail;
            }
        }
    }
    if (h->want_ptr && h->ptr != NULL) {
        fprintf(f, "#pointer\taddr\tsteps\n");
        for (i = 0; i < (size_t)(amax - amin + 1); i++) {
            int64_t addr = amin + (int64_t)i;
            size_t at = (size_t)(addr - h->lo);
            if (fprintf(f, "%lld\t%llu\n", (long long)addr,
                        (unsigned long long)h->ptr[at]) < 0) {
                goto io_fail;
            }
        }
    }
    if (fclose(f) != 0) {
        fprintf(stderr, "[bf_run] error: cannot close heatmap data '%s'\n", path);
        return -1;
    }
    return 0;

io_fail:
    fprintf(stderr, "[bf_run] error: failed writing heatmap data '%s'\n", path);
    fclose(f);
    return -1;
}

/*
 * 按「BF 指令区间 -> 区域号」映射聚合代码热力（给汇编级热力图使用）。
 *
 * 映射文件是 TSV（`#` 开头为注释）：
 *     start<TAB>end<TAB>region
 * 区间为左闭右开 [start, end)，以**原始 BF 指令字符**（不是字节偏移；
 * 生成器只输出 BF 指令字符，因此两者相等）计数，且必须恰好铺满
 * [0, n_cmd) —— 不允许空洞或重叠，出现不一致就报错，避免静默给出错误热力。
 *
 * 输出 TSV：`#region<TAB>id<TAB>exec`，每行一个区域号（含 0 次），按 id 升序。
 * 聚合在运行结束后一次完成：展开折叠操作 op_len，按区间重叠长度累加
 * op_exec[i] * overlap，O(n_ops + 段数)。
 */
typedef struct {
    uint64_t start;
    uint64_t end;
    uint32_t region;
} HeatRegionSeg;

static int heat_write_regions(const char *map_path, const char *out_path,
                              const Heat *h, size_t n_cmd)
{
    FILE *f = NULL;
    FILE *out = NULL;
    HeatRegionSeg *segs = NULL;
    size_t nseg = 0;
    size_t cap = 0;
    uint64_t prev_end = 0;
    uint64_t max_region = 0;
    uint64_t total = 0;
    char line[512];
    size_t lineno = 0;
    uint64_t *counts = NULL;
    size_t i;
    size_t si;
    uint64_t pos;
    int rc = -1;

    f = fopen(map_path, "rb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot open heatmap region map '%s': %s\n",
                map_path, strerror(errno));
        return -1;
    }
    while (fgets(line, sizeof(line), f) != NULL) {
        char *p = line;
        char *rest;
        unsigned long long s, e, r;
        int used = 0;
        size_t len;

        lineno++;
        while (*p == ' ' || *p == '\t') {
            p++;
        }
        if (*p == '\0' || *p == '\n' || *p == '\r' || *p == '#') {
            continue;
        }
        len = strlen(line);
        if (len == sizeof(line) - 1 && line[len - 1] != '\n' && !feof(f)) {
            fprintf(stderr, "[bf_run] error: %s line %llu too long\n", map_path,
                    (unsigned long long)lineno);
            goto done;
        }
        if (sscanf(p, "%llu %llu %llu %n", &s, &e, &r, &used) != 3) {
            fprintf(stderr,
                    "[bf_run] error: %s line %llu: expected 'start end region'\n",
                    map_path, (unsigned long long)lineno);
            goto done;
        }
        rest = p + used;
        while (*rest == ' ' || *rest == '\t' || *rest == '\n' || *rest == '\r') {
            rest++;
        }
        if (*rest != '\0') {
            fprintf(stderr, "[bf_run] error: %s line %llu: trailing garbage\n",
                    map_path, (unsigned long long)lineno);
            goto done;
        }
        if (s > e || e > (unsigned long long)n_cmd || r > 0xffffffffULL) {
            fprintf(stderr,
                    "[bf_run] error: %s line %llu: range [%llu,%llu) or region "
                    "%llu out of bounds\n",
                    map_path, (unsigned long long)lineno, s, e, r);
            goto done;
        }
        if (s != prev_end) {
            fprintf(stderr,
                    "[bf_run] error: %s line %llu: region map must cover "
                    "[0,%llu) exactly (expected start %llu, got %llu)\n",
                    map_path, (unsigned long long)lineno,
                    (unsigned long long)n_cmd, (unsigned long long)prev_end, s);
            goto done;
        }
        if (s == e) {
            continue;
        }
        if (nseg == cap) {
            size_t newcap = (cap == 0) ? 256 : cap * 2;
            HeatRegionSeg *ns = (HeatRegionSeg *)realloc(
                segs, newcap * sizeof(*segs));
            if (ns == NULL) {
                fprintf(stderr, "[bf_run] error: out of memory (region map)\n");
                goto done;
            }
            segs = ns;
            cap = newcap;
        }
        segs[nseg].start = s;
        segs[nseg].end = e;
        segs[nseg].region = (uint32_t)r;
        nseg++;
        if (r > max_region) {
            max_region = r;
        }
        prev_end = e;
    }
    if (ferror(f)) {
        fprintf(stderr, "[bf_run] error: cannot read heatmap region map '%s'\n",
                map_path);
        goto done;
    }
    if (prev_end != (uint64_t)n_cmd) {
        fprintf(stderr,
                "[bf_run] error: %s: region map covers %llu of %llu BF commands\n",
                map_path, (unsigned long long)prev_end,
                (unsigned long long)n_cmd);
        goto done;
    }

    counts = (uint64_t *)calloc((size_t)max_region + 1, sizeof(uint64_t));
    if (counts == NULL) {
        fprintf(stderr, "[bf_run] error: out of memory (region counts)\n");
        goto done;
    }

    si = 0;
    pos = 0;
    for (i = 0; i < h->n_ops; i++) {
        uint64_t op_len = h->op_len[i];
        uint64_t op_end = pos + op_len;
        uint64_t cnt = h->op_exec[i];
        while (si < nseg && segs[si].end <= pos) {
            si++;
        }
        while (pos < op_end) {
            uint64_t upto;
            uint64_t overlap;
            if (si >= nseg || segs[si].start > pos) {
                fprintf(stderr,
                        "[bf_run] error: internal region map mismatch at BF "
                        "command %llu\n",
                        (unsigned long long)pos);
                goto done;
            }
            upto = (op_end < segs[si].end) ? op_end : segs[si].end;
            overlap = upto - pos;
            if (cnt != 0) {
                counts[segs[si].region] += cnt * overlap;
                total += cnt * overlap;
            }
            pos = upto;
            if (pos >= segs[si].end) {
                si++;
            }
        }
    }
    if (pos != (uint64_t)n_cmd) {
        fprintf(stderr,
                "[bf_run] error: internal region aggregation covered %llu of "
                "%llu BF commands\n",
                (unsigned long long)pos, (unsigned long long)n_cmd);
        goto done;
    }

    out = fopen(out_path, "wb");
    if (out == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create region heat data '%s': %s\n",
                out_path, strerror(errno));
        goto done;
    }
    if (fprintf(out, "#region\tid\texec\n") < 0) {
        goto write_fail;
    }
    for (i = 0; i <= (size_t)max_region; i++) {
        if (fprintf(out, "%llu\t%llu\n", (unsigned long long)i,
                    (unsigned long long)counts[i]) < 0) {
            goto write_fail;
        }
    }
    if (fprintf(out, "#total\t%llu\n", (unsigned long long)total) < 0) {
        goto write_fail;
    }
    if (fclose(out) != 0) {
        out = NULL;
        fprintf(stderr, "[bf_run] error: cannot close region heat data '%s'\n",
                out_path);
        goto done;
    }
    out = NULL;
    rc = 0;
    goto done;

write_fail:
    fprintf(stderr, "[bf_run] error: failed writing region heat data '%s'\n",
            out_path);

done:
    if (out != NULL) {
        fclose(out);
    }
    if (f != NULL) {
        fclose(f);
    }
    free(counts);
    free(segs);
    return rc;
}

static void heat_free(Heat *h)
{
    free(h->op_exec);
    free(h->op_len);
    free(h->acc);
    free(h->ptr);
    free(h->pdiff);
    memset(h, 0, sizeof(*h));
}

