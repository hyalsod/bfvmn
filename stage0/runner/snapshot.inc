/* ==========================================================================
 * 8. 磁带快照（--snapshot-every / --snapshot-dir）
 * ========================================================================== */

/* 最细快照间隔。再密就只是在给磁盘做压力测试，而不是观察程序行为。 */
#define SNAP_MIN_INTERVAL 1000u

typedef struct {
    const char *dir;  /* 输出目录 */
    uint64_t every;   /* 每多少个磁带写操作拍一张（>= SNAP_MIN_INTERVAL） */
    uint64_t next_at; /* 触发下一张的 write_ops 阈值 */
    uint64_t count;   /* 已写出的快照张数 */
    FILE *index;      /* dir/index.tsv */
} Snapper;

/* 目录分隔符：路径已以分隔符结尾时返回空串，避免拼出 "dir//file" */
static const char *dir_sep_tail(const char *dir)
{
    size_t n = strlen(dir);
    if (n > 0) {
        if (dir[n - 1] == '/') {
            return "";
        }
#ifdef _WIN32
        if (dir[n - 1] == '\\') {
            return "";
        }
#endif
    }
    return "/";
}

/* 判断路径是否已是已存在目录 */
static int is_dir(const char *path)
{
    struct stat st;
    if (stat(path, &st) != 0) {
        return 0;
    }
#ifdef _WIN32
    return (st.st_mode & _S_IFMT) == _S_IFDIR;
#else
    return S_ISDIR(st.st_mode);
#endif
}

/* 创建单个目录；已存在返回 0 */
static int make_one_dir(const char *path)
{
#ifdef _WIN32
    if (_mkdir(path) == 0) {
        return 0;
    }
#else
    if (mkdir(path, 0777) == 0) {
        return 0;
    }
#endif
    return (errno == EEXIST) ? 0 : -1;
}

/* 递归创建目录（近似 mkdir -p）；'/' 与 '\\' 都当分隔符处理 */
static int mkdir_p(const char *path)
{
    char *buf;
    size_t n;
    size_t i;

    if (path == NULL || path[0] == '\0') {
        return -1;
    }
    if (is_dir(path)) {
        return 0; /* 已经存在，直接复用（不清理旧文件） */
    }
    n = strlen(path);
    buf = (char *)xmalloc(n + 1);
    memcpy(buf, path, n + 1);

    for (i = 1; i < n; i++) {
        int sep;
#ifdef _WIN32
        sep = (buf[i] == '/' || buf[i] == '\\');
#else
        sep = (buf[i] == '/');
#endif
        if (!sep) {
            continue;
        }
        if (buf[i - 1] == '\0') {
            continue; /* 连续分隔符，上一个已经处理过 */
        }
        buf[i] = '\0';
        if (make_one_dir(buf) != 0) {
            free(buf);
            return -1;
        }
        buf[i] = '/'; /* 回写统一分隔符，Windows 同样接受 */
    }
    if (make_one_dir(buf) != 0) {
        free(buf);
        return -1;
    }
    free(buf);
    return 0;
}

/* 建立输出目录并写索引表头；0 成功，-1 失败（已打印原因） */
static int snap_open(Snapper *s)
{
    char *path;
    size_t n;

    s->count = 0;
    s->next_at = s->every;
    s->index = NULL;

    if (mkdir_p(s->dir) != 0) {
        fprintf(stderr, "[bf_run] error: cannot create --snapshot-dir '%s': %s\n",
                s->dir, strerror(errno));
        return -1;
    }

    n = strlen(s->dir) + strlen(dir_sep_tail(s->dir)) + sizeof("index.tsv") + 1;
    path = (char *)xmalloc(n);
    snprintf(path, n, "%s%sindex.tsv", s->dir, dir_sep_tail(s->dir));

    s->index = fopen(path, "wb");
    if (s->index == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create snapshot index '%s': %s\n", path,
                strerror(errno));
        free(path);
        return -1;
    }
    free(path);

    if (fprintf(s->index,
                "seq\tsteps\twrite_ops\tmin_addr\tmax_addr\tbytes\tfile\n") < 0 ||
        fflush(s->index) != 0) {
        fprintf(stderr, "[bf_run] error: cannot write snapshot index\n");
        fclose(s->index);
        s->index = NULL;
        return -1;
    }
    return 0;
}

/*
 * 拍一张快照：把当前已触及区间 [a0, a1] 的磁带裸字节写进
 * dir/snapshot_NNNNNNNN.bin，并往 index.tsv 追加一行。
 *
 * 区间按 [lo, lo+cap) 夹紧 —— run_program 的热循环用局部变量维护磁带，
 * 快照必须读那份实时状态，而不是可能落后的 Tape 结构体。
 *
 * 返回 0 成功，-1 失败（已打印具体路径）。失败是致命的：诊断数据静默
 * 缺失比直接报错更难查。
 */
static int snap_take(Snapper *s, const unsigned char *mem, size_t cap, int64_t lo,
                     int64_t amin, int64_t amax, uint64_t steps, uint64_t wops)
{
    int64_t a0 = amin;
    int64_t a1 = amax;
    int64_t last = lo + (int64_t)cap - 1;
    uint64_t bytes;
    char name[64];
    char *path;
    size_t plen;
    FILE *f;
    size_t done = 0;

    if (a0 < lo) {
        a0 = lo;
    }
    if (a1 > last) {
        a1 = last;
    }
    bytes = (a1 >= a0) ? (uint64_t)(a1 - a0 + 1) : 0;

    snprintf(name, sizeof(name), "snapshot_%08llu.bin",
             (unsigned long long)(s->count + 1));
    plen = strlen(s->dir) + strlen(dir_sep_tail(s->dir)) + strlen(name) + 1;
    path = (char *)xmalloc(plen);
    snprintf(path, plen, "%s%s%s", s->dir, dir_sep_tail(s->dir), name);

    f = fopen(path, "wb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create snapshot '%s': %s\n", path,
                strerror(errno));
        free(path);
        return -1;
    }
    while (done < (size_t)bytes) {
        size_t chunk = (size_t)bytes - done;
        if (chunk > (1u << 20)) {
            chunk = (1u << 20);
        }
        if (fwrite(mem + (size_t)(a0 - lo) + done, 1, chunk, f) != chunk) {
            fprintf(stderr, "[bf_run] error: write failed for snapshot '%s'\n", path);
            fclose(f);
            free(path);
            return -1;
        }
        done += chunk;
    }
    if (fclose(f) != 0) {
        fprintf(stderr, "[bf_run] error: cannot close snapshot '%s'\n", path);
        free(path);
        return -1;
    }

    s->count++;
    if (fprintf(s->index, "%llu\t%llu\t%llu\t%lld\t%lld\t%llu\t%s\n",
                (unsigned long long)s->count, (unsigned long long)steps,
                (unsigned long long)wops, (long long)a0, (long long)a1,
                (unsigned long long)bytes, name) < 0 ||
        fflush(s->index) != 0) {
        fprintf(stderr, "[bf_run] error: cannot append to snapshot index\n");
        free(path);
        return -1;
    }
    free(path);

    /*
     * 下一个快照点：本次拍完后 next_at 前进一个间隔。
     *
     * 调用方保证只在 wops 恰好等于 next_at 时调用（OP_ADD 按边界切段、
     * OP_IN 每次只写 1 个操作），所以这里直接 +every 即可，不会跳过
     * 任何一个整数倍。
     */
    if (s->next_at > UINT64_MAX - s->every) {
        s->next_at = UINT64_MAX; /* 已到计数上限：不再触发 */
    } else {
        s->next_at += s->every;
    }
    return 0;
}

/* 关闭索引文件；可重复调用 */
static void snap_close(Snapper *s)
{
    if (s->index != NULL) {
        fclose(s->index);
        s->index = NULL;
    }
}

/* ==========================================================================
 * 9. 像素视图（--pixel / --pixel-window / --pixel-bmp）
 * ========================================================================== */

/* 默认刷新间隔：100 万个磁带写操作。密了只会把时间花在绘图上。 */
#define PIXEL_DEFAULT_EVERY 1000000ull

/* 窗口里一个磁带像素的最小/最大放大倍数。放大是整数倍最近邻缩放：
   位图数据保持原始 WxH 不动，只是让它铺满客户区，磁带的 1 个像素
   变成屏幕上的 scale x scale 个方格 —— 不插值，颜色不会被搅浑。 */
#define PIXEL_MIN_SCALE 1
#define PIXEL_MAX_SCALE 64
