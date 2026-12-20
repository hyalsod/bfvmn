/* ==========================================================================
 * 13. 收尾：dump 磁带、打印统计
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
                "\"tape_capacity\":%llu,\"output_bytes\":%llu,\"snapshots\":%llu,"
                "\"pixel_frames\":%llu,"
                "\"jit_chunks\":%llu,\"jit_code_bytes\":%llu,\"jit_entries\":%llu,"
                "\"load_seconds\":%.6f,\"parse_seconds\":%.6f,\"run_seconds\":%.6f,"
                "\"wall_seconds\":%.6f,"
                "\"steps_per_second\":%.0f,\"stop\":\"%s\"}\n",
                (unsigned long long)st->steps, (unsigned long long)st->dispatched,
                (unsigned long long)pi->n_ops, (unsigned long long)pi->n_cmd,
                (unsigned long long)cfg->prog_bytes, (long long)st->min_addr,
                (long long)st->max_addr,
                (unsigned long long)(st->max_addr - st->min_addr + 1),
                (unsigned long long)tape->cap, (unsigned long long)out_bytes,
                (unsigned long long)st->snapshots,
                (unsigned long long)st->pixel_frames,
                (unsigned long long)st->jit_chunks, (unsigned long long)st->jit_code_bytes,
                (unsigned long long)st->jit_entries, load_seconds, parse_seconds,
                st->run_seconds, wall, rate,
                st->stop == STOP_NORMAL
                    ? "normal"
                    : (st->stop == STOP_LIMIT
                           ? "max_steps"
                           : (st->stop == STOP_TAPE
                                  ? "tape"
                                  : (st->stop == STOP_SNAP
                                         ? "snapshot"
                                         : (st->stop == STOP_HEAT ? "heatmap"
                                                                  : "io")))));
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
    if (cfg->fast)
        fprintf(stderr, "[bf_run] jit       : %llu chunks, %llu bytes, %llu entries\n",
                (unsigned long long)st->jit_chunks, (unsigned long long)st->jit_code_bytes,
                (unsigned long long)st->jit_entries);
    if (cfg->snapshot_dir != NULL) {
        fprintf(stderr, "[bf_run] snapshots : %llu files in '%s' (every %llu write ops)\n",
                (unsigned long long)st->snapshots, cfg->snapshot_dir,
                (unsigned long long)cfg->snapshot_every);
    }
    if (cfg->pixel) {
        fprintf(stderr,
                "[bf_run] pixel     : %dx%d base=%lld, %llu frames rendered "
                "(every %llu write ops)\n",
                cfg->pixel_cols, cfg->pixel_rows, (long long)cfg->pixel_base,
                (unsigned long long)st->pixel_frames,
                (unsigned long long)cfg->pixel_every);
    }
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
 * 14. main
 * ========================================================================== */

