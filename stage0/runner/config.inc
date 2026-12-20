/* ========================================================================== 
 * 10. 运行期统计
 * ========================================================================== */

typedef enum {
    STOP_NORMAL = 0,
    STOP_LIMIT, /* 超过 --max-steps → 退出码 3 */
    STOP_TAPE,  /* 磁带越界 / 分配失败 → 退出码 1 */
    STOP_IO,    /* 输入输出错误 → 退出码 1 */
    STOP_SNAP,  /* 快照写盘失败 → 退出码 1 */
    STOP_HEAT   /* 热力图计数内存分配失败 → 退出码 1 */
} StopReason;

typedef struct {
    uint64_t steps;        /* 步数（逐字符语义，与折叠无关） */
    uint64_t dispatched;   /* 实际派发的折叠操作数 */
    uint64_t jit_chunks, jit_code_bytes, jit_entries;
    uint64_t snapshots;    /* 已写出的磁带快照张数 */
    uint64_t pixel_frames; /* 已渲染的像素帧数 */
    int64_t min_addr;      /* 到达过的最小地址 */
    int64_t max_addr;      /* 到达过的最大地址 */
    StopReason stop;
    int guest_exited, guest_status;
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
 * 11. 配置与命令行
 * ========================================================================== */

typedef struct {
    const char *prog_path;
    const char *input_path;
    const char *output_path;
    const char *dump_path;
    const char *snapshot_dir;  /* NULL = 不快照 */
    const char *pixel_bmp;     /* NULL = 不写 BMP */
    const char *heat_code;     /* 代码执行次数热力图 BMP；NULL = 关闭 */
    const char *heat_mem;      /* 内存访问热力图 BMP */
    const char *heat_ptr;      /* 内存指针热力图 BMP */
    const char *heat_data;     /* 原始计数 TSV */
    const char *heat_region_map;  /* BF 区间 -> 区域号映射 TSV */
    const char *heat_region_data; /* 按区域聚合的代码热力 TSV */
    char *heat_dir;            /* --heatmap 默认输出目录（堆分配，可 NULL） */
    uint64_t prog_bytes;       /* 程序文件字节数（统计用） */
    uint64_t max_steps;        /* 0 = 无限 */
    uint64_t snapshot_every;   /* 每多少个磁带写操作拍一张；0 = 关闭 */
    uint64_t pixel_every;      /* 每多少个磁带写操作刷新一次 */
    int64_t pixel_base;        /* 像素 0 对应的磁带地址 */
    size_t heat_width;         /* 热力图每行格数；0 = 自动≈正方形 */
    size_t max_tape;           /* 0 = 不限制 */
    int fold;                  /* 1 = 折叠（默认） */
    int fast;                  /* --fast：允许热循环 JIT，禁用扩展观测功能 */
    int quiet;
    int stats_json;
    int check_only;
    int allow_negative;
    int linux_syscalls;
    int trace_syscalls;
    int heatmap_all;           /* --heatmap：默认在 <程序名>_heatmap/ 写三张 */
    int pixel;                 /* 1 = 启用像素视图 */
    int pixel_window;
    int pixel_cols;
    int pixel_rows;
} Config;

static void usage(FILE *f)
{
    fputs(
        "bf_run - standard Brainfuck (stage0) interpreter, C99, gcc -O2\n"
        "\n"
        "Usage:\n"
        "  bf_run [options] program.(bf|bfc) [input-file]\n"
        "\n"
        "Positional arguments:\n"
        "  program.bf            Brainfuck program file (required)\n"
        "                        .bfc (compressed) is accepted and auto-detected\n"
        "  input-file            data fed to ',' instructions (same as -i)\n"
        "\n"
        "Options:\n"
        "  -o, --output FILE     write program output to FILE instead of stdout\n"
        "  -i, --input FILE      read ',' input from FILE instead of stdin\n"
        "      --max-steps N     abort (exit 3) once more than N steps ran (0 = unlimited)\n"
        "      --max-tape N      tape span limit in bytes (default 67108864 = 1<<26, 0 = unlimited)\n"
        "      --allow-negative  let the data pointer go below address 0 (tape grows left)\n"
        "      --no-fold         disable run-length folding of + - > < (same steps, slower)\n"
        "      --fast            enable x86-64 JIT; disallows snapshots, pixel, and heatmaps\n"
        "      --dump-tape FILE  at exit write tape cells [min..max] as raw bytes to FILE\n"
        "      --snapshot-every N\n"
        "                        every N tape-write ops (executed + - , characters,\n"
        "                        min 1000) save one tape snapshot to --snapshot-dir\n"
        "      --snapshot-dir DIR\n"
        "                        directory for snapshots (created if missing);\n"
        "                        receives snapshot_NNNNNNNN.bin + index.tsv\n"
        "      --pixel WxH       view the tape as a 24-bit BMP pixel array of W x H\n"
        "                        pixels; each pixel = 3 tape bytes (B,G,R), so it\n"
        "                        consumes W*H*3 cells (BMP header NOT included)\n"
        "      --pixel-window    show the pixel view in a window (Windows); the image\n"
        "                        is auto-enlarged, resize the window to rescale,\n"
        "                        wheel or +/- to zoom, F to fit again\n"
        "      --pixel-bmp FILE  write the pixel view to FILE as a 24-bit BMP on exit\n"
        "      --pixel-base N    tape address of the first byte shown (default 0)\n"
        "      --pixel-every N   refresh every N tape-write ops (default 1000000)\n"
        "      --heatmap         enable code + memory + pointer heatmaps; default\n"
        "                        outputs go to <program-stem>_heatmap/ next to the\n"
        "                        program (code.bmp, memory.bmp, pointer.bmp)\n"
        "      --heatmap-code FILE\n"
        "                        at exit write a code execution-count heatmap BMP\n"
        "                        (one cell per original BF command character)\n"
        "      --heatmap-mem FILE\n"
        "                        at exit write a memory access-count heatmap BMP\n"
        "                        (one cell per tape address touched by + - . , [ ])\n"
        "      --heatmap-ptr FILE\n"
        "                        at exit write a pointer-position heatmap BMP\n"
        "                        (steps spent with the data pointer at each address)\n"
        "      --heatmap-width N  cells per heatmap row (default auto: roughly\n"
        "                        square, width = ceil(sqrt(cells)))\n"
        "      --heatmap-data FILE\n"
        "                        at exit write raw heatmap counts as TSV\n"
        "                        (sections for enabled heatmaps)\n"
        "      --heatmap-region-map FILE\n"
        "                        aggregate code heat over BF command ranges in\n"
        "                        FILE (TSV: start, end, region; covers [0,N))\n"
        "      --heatmap-region-data FILE\n"
        "                        at exit write per-region code heat TSV\n"
        "                        (#region\\tid\\texec; requires a region map)\n"
        "      --stats-json      print run statistics as JSON on stderr\n"
        "      --linux-syscalls  enable the Linux RV32 syscall transport (BFSC1/BFSC2)\n"
        "      --trace-syscalls  print syscall requests and replies to stderr\n"
        "                        (requires --linux-syscalls; also with --quiet)\n"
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
        "Tape-write op (for --snapshot-every):\n"
        "  One write op = one executed '+' '-' ',' character, counted the same\n"
        "  way as steps. Snapshot points therefore do not depend on folding.\n"
        "  Snapshots are taken at exact multiples of N: a folded op that leaps\n"
        "  over several multiples is split at each boundary, so folded and\n"
        "  --no-fold runs produce the SAME snapshot sequence.\n"
        "\n"
        "Exit codes:\n"
        "  0 ok, 1 runtime/IO/allocation error, 2 parse error (bad brackets),\n"
        "  3 --max-steps exceeded\n"
        "\n"
        "Examples:\n"
        "  bf_run hello.bf\n"
        "  bf_run --stats-json --max-steps 2000000 big.bf input.bin\n"
        "  bf_run --check huge_program.bf\n"
        "  bf_run --no-fold --quiet prog.bf\n"
        "  bf_run build/md5.bfc input.bin      # compressed, same steps\n"
        "  bf_run --pixel 64x32 --pixel-window --pixel-every 500000 prog.bf\n"
        "  bf_run --pixel 128x64 --pixel-window --pixel-bmp mem.bmp prog.bf\n"
        "  bf_run --heatmap prog.bf   # -> prog_heatmap/{code,memory,pointer}.bmp\n",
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
    cfg->pixel_every = PIXEL_DEFAULT_EVERY;
    cfg->pixel_base = 0;
    cfg->heat_width = 0; /* 0 = 自动选每行格数，使图像大概呈正方形 */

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
        if (strcmp(arg, "--fast") == 0) {
            cfg->fast = 1;
            continue;
        }
        if (strcmp(arg, "--quiet") == 0) {
            cfg->quiet = 1;
            continue;
        }
        if (strcmp(arg, "--linux-syscalls") == 0) {
            cfg->linux_syscalls = 1;
            continue;
        }
        if (strcmp(arg, "--trace-syscalls") == 0) {
            cfg->trace_syscalls = 1;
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
        if (strcmp(arg, "--heatmap") == 0) {
            cfg->heatmap_all = 1;
            continue;
        }
        if (strcmp(arg, "--pixel-window") == 0) {
            cfg->pixel = 1;
            cfg->pixel_window = 1;
            continue;
        }
        if ((v = opt_value(arg, "--pixel", argc, argv, &i)) != NULL) {
            int pw = 0;
            int ph = 0;
            if (parse_pixel_geometry(v, &pw, &ph) != 0) {
                die(1, "invalid --pixel geometry '%s' (expected WxH, e.g. 64x32)", v);
            }
            cfg->pixel = 1;
            cfg->pixel_cols = pw;
            cfg->pixel_rows = ph;
            continue;
        }
        if ((v = opt_value(arg, "--pixel-bmp", argc, argv, &i)) != NULL) {
            cfg->pixel = 1;
            cfg->pixel_bmp = v;
            continue;
        }
        if ((v = opt_value(arg, "--pixel-base", argc, argv, &i)) != NULL) {
            /* 允许负地址：磁带本来就能向负方向增长 */
            char *end = NULL;
            long long n;
            errno = 0;
            n = strtoll(v, &end, 0);
            if (errno != 0 || end == v || end == NULL || *end != '\0') {
                die(1, "invalid value for --pixel-base: '%s'", v);
            }
            cfg->pixel_base = (int64_t)n;
            cfg->pixel = 1;
            continue;
        }
        if ((v = opt_value(arg, "--pixel-every", argc, argv, &i)) != NULL) {
            uint64_t n = parse_u64(v, "--pixel-every");
            if (n == 0) {
                die(1, "--pixel-every must be >= 1");
            }
            cfg->pixel_every = n;
            cfg->pixel = 1;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-code", argc, argv, &i)) != NULL) {
            cfg->heat_code = v;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-mem", argc, argv, &i)) != NULL) {
            cfg->heat_mem = v;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-ptr", argc, argv, &i)) != NULL) {
            cfg->heat_ptr = v;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-data", argc, argv, &i)) != NULL) {
            cfg->heat_data = v;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-region-map", argc, argv, &i)) != NULL) {
            cfg->heat_region_map = v;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-region-data", argc, argv, &i)) != NULL) {
            cfg->heat_region_data = v;
            continue;
        }
        if ((v = opt_value(arg, "--heatmap-width", argc, argv, &i)) != NULL) {
            uint64_t n = parse_u64(v, "--heatmap-width");
            if (n == 0 || n > 1000000) {
                die(1, "--heatmap-width must be in 1..1000000 (got %llu)",
                    (unsigned long long)n);
            }
            cfg->heat_width = (size_t)n;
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
        if ((v = opt_value(arg, "--snapshot-every", argc, argv, &i)) != NULL) {
            uint64_t n = parse_u64(v, "--snapshot-every");
            if (n < (uint64_t)SNAP_MIN_INTERVAL) {
                /* 太密的间隔只会让磁盘 IO 盖住程序本身的行为；直接拒绝，
                   而不是悄悄夹到 1000 —— 静默改用户的参数比报错更坑。 */
                die(1,
                    "--snapshot-every must be >= %u (got %llu); "
                    "one snapshot every few writes is not useful",
                    (unsigned)SNAP_MIN_INTERVAL, (unsigned long long)n);
            }
            cfg->snapshot_every = n;
            continue;
        }
        if ((v = opt_value(arg, "--snapshot-dir", argc, argv, &i)) != NULL) {
            cfg->snapshot_dir = v;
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

    /*
     * --heatmap：一键开启三项热力图。默认输出目录是程序文件同级的
     * <去扩展名程序名>_heatmap/；用户显式给出的 --heatmap-* 路径优先。
     */
    if (cfg->heatmap_all) {
        const char *p = cfg->prog_path;
        const char *base = p;
        const char *dot = NULL;
        const char *q;
        size_t prefix_len;
        size_t stem_len;
        size_t dir_len;
        char *dir;
        static const char suffix[] = "_heatmap";

        for (q = p; *q != '\0'; q++) {
            if (*q == '/' || *q == '\\') {
                base = q + 1;
            }
        }
        for (q = base; *q != '\0'; q++) {
            if (*q == '.') {
                dot = q;
            }
        }
        prefix_len = (size_t)(base - p);
        stem_len = (dot != NULL && dot > base) ? (size_t)(dot - base) : strlen(base);
        dir_len = prefix_len + stem_len + strlen(suffix);
        dir = (char *)xmalloc(dir_len + 1);
        memcpy(dir, p, prefix_len);
        memcpy(dir + prefix_len, base, stem_len);
        memcpy(dir + prefix_len + stem_len, suffix, strlen(suffix) + 1);
        cfg->heat_dir = dir;

        if (cfg->heat_code == NULL) {
            size_t n = dir_len + 1 + sizeof("code.bmp");
            char *path = (char *)xmalloc(n);
            snprintf(path, n, "%s/code.bmp", dir);
            cfg->heat_code = path;
        }
        if (cfg->heat_mem == NULL) {
            size_t n = dir_len + 1 + sizeof("memory.bmp");
            char *path = (char *)xmalloc(n);
            snprintf(path, n, "%s/memory.bmp", dir);
            cfg->heat_mem = path;
        }
        if (cfg->heat_ptr == NULL) {
            size_t n = dir_len + 1 + sizeof("pointer.bmp");
            char *path = (char *)xmalloc(n);
            snprintf(path, n, "%s/pointer.bmp", dir);
            cfg->heat_ptr = path;
        }
    }

    /* 快照的两个选项必须同时给出：只有频率没有目录无处可写，只有目录没有
       频率则永远不触发。与其猜一个默认值，不如要求调用方把话说清楚。 */
    if (cfg->snapshot_every != 0 && cfg->snapshot_dir == NULL) {
        die(1, "--snapshot-every requires --snapshot-dir DIR");
    }
    if (cfg->snapshot_dir != NULL && cfg->snapshot_every == 0) {
        die(1, "--snapshot-dir requires --snapshot-every N");
    }
    if (cfg->snapshot_dir != NULL && cfg->snapshot_dir[0] == '\0') {
        die(1, "--snapshot-dir must not be empty");
    }

    /* 像素视图：尺寸和「往哪儿看」都必须明确 */
    if (cfg->trace_syscalls && !cfg->linux_syscalls) {
        die(1, "--trace-syscalls requires --linux-syscalls");
    }
    if (cfg->pixel && cfg->linux_syscalls) {
        die(1, "--linux-syscalls cannot be combined with pixel input");
    }
    if (cfg->pixel) {
        if (cfg->pixel_cols <= 0 || cfg->pixel_rows <= 0) {
            die(1,
                "--pixel-window / --pixel-bmp need a geometry: "
                "pass --pixel WxH (e.g. --pixel 64x32)");
        }
        if (!cfg->pixel_window && cfg->pixel_bmp == NULL) {
            die(1, "--pixel needs an output: add --pixel-window or --pixel-bmp FILE");
        }
        if (cfg->pixel_bmp != NULL && cfg->pixel_bmp[0] == '\0') {
            die(1, "--pixel-bmp must not be empty");
        }
    }

    /* 热力图：路径不能为空；--heatmap-data 必须配合至少一个热力图 */
    if (cfg->heat_code != NULL && cfg->heat_code[0] == '\0') {
        die(1, "--heatmap-code path must not be empty");
    }
    if (cfg->heat_mem != NULL && cfg->heat_mem[0] == '\0') {
        die(1, "--heatmap-mem path must not be empty");
    }
    if (cfg->heat_ptr != NULL && cfg->heat_ptr[0] == '\0') {
        die(1, "--heatmap-ptr path must not be empty");
    }
    if (cfg->heat_data != NULL && cfg->heat_data[0] == '\0') {
        die(1, "--heatmap-data path must not be empty");
    }
    if (cfg->heat_data != NULL && cfg->heat_code == NULL && cfg->heat_mem == NULL &&
        cfg->heat_ptr == NULL) {
        die(1,
            "--heatmap-data requires at least one of --heatmap-code, "
            "--heatmap-mem, --heatmap-ptr");
    }
    if ((cfg->heat_region_map != NULL) != (cfg->heat_region_data != NULL)) {
        die(1, "--heatmap-region-map and --heatmap-region-data must be given together");
    }
    if (cfg->heat_region_map != NULL && cfg->heat_region_map[0] == '\0') {
        die(1, "--heatmap-region-map path must not be empty");
    }
    if (cfg->heat_region_data != NULL && cfg->heat_region_data[0] == '\0') {
        die(1, "--heatmap-region-data path must not be empty");
    }
    if (cfg->fast &&
        (cfg->snapshot_dir != NULL || cfg->pixel || cfg->heatmap_all ||
         cfg->heat_code != NULL || cfg->heat_mem != NULL || cfg->heat_ptr != NULL ||
         cfg->heat_data != NULL || cfg->heat_region_map != NULL ||
         cfg->heat_region_data != NULL)) {
        die(1, "--fast cannot be combined with snapshots, pixel, or heatmap options");
    }
}

