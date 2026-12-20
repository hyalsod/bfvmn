/* ==========================================================================
 * 12. 解释执行
 * ========================================================================== */

/*
 * 主循环。
 *
 * 热点约定：
 *   - mem / lo / off / a 都是局部变量，只有扩容时才从 Tape 取回新值；
 *   - 数据指针同时用两种形式维护：a（绝对地址，统计与报错用）与
 *     off（在 mem 中的下标）；
 *   - 单元运算统一走无符号算术：
 *       *cp = (unsigned char)((unsigned)*cp + (unsigned)ip->v);
 *     对 v 的正负与大小都正确，且不会触发有符号溢出（UB）。
 */
/* 少数超长循环的跨度或代价放不进紧凑布局，仍可按轮数一次性累加。 */
static uint64_t wide_transfer(const Op *ip, size_t count, unsigned char *cell,
                              int64_t left, int64_t right, uint64_t budget, unsigned n)
{
    int64_t pos = 0;
    uint64_t cost = 1;
    for (size_t j = 1; j + 1 < count; ++j) {
        int64_t v = ip[j].v;
        if (ip[j].op == OP_MOVE) {
            pos += v;
            if (pos < left || pos > right) return 0;
        }
        cost += (uint64_t)(v < 0 ? -v : v);
    }
    if (budget == 0 || cost > (budget - 1) / n) return 0;
    for (size_t j = 1; j + 1 < count; ++j) {
        if (ip[j].op == OP_MOVE) pos += ip[j].v;
        else cell[pos] += n * (unsigned)ip[j].v;
    }
    return 1 + n * cost;
}

/* 已验证跨度和预算，按每个目标的增量直接写入。 */
static inline void add_targets(const Op *ip, unsigned char *cell, unsigned n)
{
    unsigned char *base = cell - ip[1].aux;
    for (unsigned j = 0; j < ip[2].kind; ++j) {
        const Op *target = ip + 3 + j;
        base[target->aux] += n * target->kind;
    }
}

/* 增量为偶数时，先约去它和 256 的最大公因数。若初值无法整除，
 * 单元永远不会变为零，以 0 标记这种情况。 */
static inline unsigned loop_iterations(const Op *ip, unsigned x)
{
    if (ip->kind == LOOP_CLEAR) return x;
    if (ip->kind != LOOP_EVEN) return (unsigned char)(x * ip[1].kind);
    unsigned delta = ip[1].kind;
    if (delta == 0) return 0;
    unsigned divisor = delta & (0u - delta);
    if (x % divisor != 0) return 0;
    return (x / divisor * iteration_factor(delta / divisor)) & (255 / divisor);
}

/*
 * 常规 BF 程序的专用执行循环。
 *
 * 绝大多数运行只需要折叠、磁带、标准输入输出和步数统计。把这些运行
 * 从通用循环中分出来，可以让编译器看到更短的控制流，也避免每条指令
 * 都检查快照、像素和热力图。Linux syscall 只在实际 I/O 时分支。
 */
static int run_program_fast(const Config *cfg, Op *ops, size_t n_ops,
                            Tape *tape, OutBuf *ob, FILE *in, RunStats *st,
                            LinuxIO *linux_io)
{
    double t0;
    size_t pc = 0;
    int64_t a = 0;
    size_t off;
    unsigned char *mem;
    int64_t lo;
    int64_t amin = 0;
    int64_t amax = 0;
    uint64_t steps = 0;
    uint64_t dispatched = 0;
    uint64_t max_steps = cfg->max_steps == 0 ? UINT64_MAX : cfg->max_steps;
    LoopCache *cache = NULL;
    LoopResult *pending = NULL;
    JitProgram native = {0};
    JitChunks chunks = {0};
    uint64_t jit_entries = 0;
    size_t pending_end = 0;
    int rc = 0;

    memset(st, 0, sizeof(*st));
    st->min_addr = 0;
    st->max_addr = 0;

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
    lo = tape->lo;
    off = (size_t)(0 - lo);
    /* 扩容后 lo 可能小于零；默认模式仍须在地址 0 处检查下溢。 */
    int64_t lower = cfg->allow_negative ? lo : 0;
    int64_t upper = tape->hi;
    t0 = now_seconds();
    if (cfg->fast && cfg->max_steps == 0 && n_ops <= 100000) {
        if (cfg->fold) {
            /* Classify nested loops from the inside out before emitting code. */
            for (size_t i = n_ops; i > 0; --i) {
                Op *ip = &ops[i - 1];
                if (ip->op == OP_JZ && ip->kind == LOOP_UNCLASSIFIED) {
                    ip->kind = LOOP_NORMAL;
                    classify_loop(ip, (size_t)ip->v - (i - 1));
                }
            }
            /* Discover cached loops before emitting native branches. */
            for (size_t i = 0; i < n_ops; ++i) {
                if (ops[i].op != OP_JZ || ops[i].kind != LOOP_NORMAL) continue;
                size_t count = (size_t)ops[i].v - i;
                if (count >= 12 && count <= LOOP_MAX_OPS)
                    prepare_cache(&cache, ops + i, count);
            }
        }
        (void)jit_compile_program(ops, n_ops, cache, &native);
    } else if (cfg->fast && cfg->max_steps == 0 && cfg->fold) {
        jit_chunks_init(&chunks, n_ops);
    }
    while (pc < n_ops) {
        JitEntryFn entry = NULL;
        size_t jit_start = 0;
        if (pending == NULL) {
            if (native.entries != NULL) entry = native.entries[pc];
            else if (chunks.items != NULL) {
                entry = jit_chunks_entry(&chunks, pc);
                jit_start = pc & ~(size_t)(JIT_CHUNK_OPS - 1);
            }
        }
        if (entry == NULL && chunks.items != NULL && pending == NULL &&
            cfg->fold && pc > 0) {
            jit_chunks_touch(&chunks, ops, n_ops, pc, cfg->fold, &cache);
            entry = jit_chunks_entry(&chunks, pc);
            if (entry != NULL) jit_start = pc & ~(size_t)(JIT_CHUNK_OPS - 1);
        }
        if (entry != NULL) {
            JitState state = {mem, off, tape->cap, lo, amin, amax, steps, lower};
            ++jit_entries;
            size_t resume = entry(&state);
            off = state.off;
            a = lo + (int64_t)off;
            amin = state.min_addr;
            amax = state.max_addr;
            steps = state.steps;
            if (resume == 0) {
                if (native.entries != NULL) pc = n_ops;
                else {
                    pc = jit_start + JIT_CHUNK_OPS;
                    if (pc > n_ops) pc = n_ops;
                }
                continue;
            }
            pc = jit_start + resume - 1;
        }
        const Op *ip = &ops[pc];
        uint64_t cost = 1;
        switch ((int)ip->op) {
        case OP_ADD: {
            cost = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : ip->v);
            mem[off] = (unsigned char)((unsigned)mem[off] + (unsigned)ip->v);
            pc++;
            break;
        }
        case OP_MOVE: {
            int64_t na = a + (int64_t)ip->v;
            cost = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : ip->v);
            if (na < lower || na >= upper) {
                if (na < 0 && !cfg->allow_negative) {
                    fprintf(stderr,
                            "[bf_run] error: data pointer moved below address 0 "
                            "(op #%llu, address %lld); use --allow-negative to permit it\n",
                            (unsigned long long)pc, (long long)a);
                    st->stop = STOP_TAPE;
                    goto fast_stop;
                }
                if (tape_ensure(tape, na, amin, amax) != 0) {
                    st->stop = STOP_TAPE;
                    goto fast_stop;
                }
                mem = tape->mem;
                lo = tape->lo;
                lower = cfg->allow_negative ? lo : 0;
                upper = tape->hi;
            }
            off = (size_t)(na - lo);
            a = na;
            if (a < amin) amin = a;
            if (a > amax) amax = a;
            pc++;
            /* 移动后经常紧接循环入口，直接处理，避免再走一次派发。 */
            if (pc < n_ops && ip[1].op == OP_JZ && cfg->fold &&
                cost <= max_steps - steps) {
                steps += cost;
                ++ip;
                goto loop_start;
            }
            break;
        }
        case OP_OUT:
            if (linux_io != NULL) {
                if (linux_io_out(linux_io, ob, in, mem[off]) != 0) {
                    st->stop = STOP_IO;
                    goto fast_stop;
                }
            } else {
                if (ob->len == IO_BUF_SIZE && ob_flush(ob) != 0) {
                    st->stop = STOP_IO;
                    goto fast_stop;
                }
                ob->buf[ob->len++] = mem[off];
                ob->total++;
            }
            pc++;
            break;
        case OP_IN: {
            int ch;
            if (ob->len && ob_flush(ob) != 0) {
                st->stop = STOP_IO;
                goto fast_stop;
            }
            ch = linux_io != NULL && linux_io->reply_pos < linux_io->reply_len
                     ? (unsigned char)linux_io->reply[linux_io->reply_pos++]
                     : ib_getc(in);
            mem[off] = (unsigned char)(ch < 0 ? 0 : ch);
            pc++;
            break;
        }
        case OP_JZ:
        loop_start: {
            if (ip->kind == LOOP_UNCLASSIFIED) {
                Op *mutable_ip = &ops[pc];
                mutable_ip->kind = LOOP_NORMAL;
                classify_loop(mutable_ip, (size_t)mutable_ip->v - pc);
            }
            if (chunks.items != NULL && pending == NULL &&
                jit_chunks_entry(&chunks, pc) == NULL) {
                jit_chunks_touch(&chunks, ops, n_ops, pc, cfg->fold, &cache);
                if (jit_chunks_entry(&chunks, pc) != NULL) continue;
            }
            unsigned char *cell = mem + off;
            unsigned x = *cell;
            uint64_t budget = max_steps - steps;
            size_t end = (size_t)ip->v;
            cost = 0;
            if (ip->kind == LOOP_CLEAR) {
                cost = 1 + 2 * x;
                if (cost <= budget) *cell = 0;
                else cost = 0;
            } else if (x == 0) {
                cost = 1;
            } else if (ip->kind == LOOP_LINEAR || ip->kind == LOOP_EVEN) {
                uint64_t n = loop_iterations(ip, x);
                int64_t low = a - ip[1].aux;
                int64_t high = a + ip[2].aux;
                /* 无法归零时只跳过预算内的完整轮次，余下部分逐项执行。 */
                if (!n && cfg->max_steps && budget) {
                    n = (budget - 1) / ip->aux;
                    end = pc + 1;
                }
                if (n && 1 + n * ip->aux <= budget && low >= lower && high < upper) {
                    if (low < amin) amin = low;
                    if (high > amax) amax = high;
                    cost = 1 + n * ip->aux;
                    add_targets(ip, cell, (unsigned char)n);
                    *cell = ip->kind == LOOP_EVEN ? (unsigned char)(x + n * ip[1].kind) : 0;
                }
            } else if (ip->kind == LOOP_WIDE) {
                unsigned n = (unsigned char)(x * ip[1].kind);
                cost = wide_transfer(ip, end - pc, cell, amin - a, amax - a, budget, n);
            } else if (ip->kind == LOOP_IF_CLEAR) {
                int64_t d = ip[4].v;
                if (a + d >= amin && a + d <= amax) {
                    cost = 4 + 2 * (x + cell[d] + (uint64_t)(d < 0 ? -d : d));
                    if (cost <= budget) *cell = cell[d] = 0;
                    else cost = 0;
                }
            } else if (ip->kind == LOOP_CACHED && pending == NULL) {
                cost = cached_loop(cache, ip, cell, amin - a, amax - a, steps, budget, &pending);
                if (pending != NULL) pending_end = end;
            } else if (ip->kind == LOOP_WALK && budget) {
                cost = run_walk_loop(&cache->shapes[ip->aux].walk, mem, &off, &a,
                                     amin, amax, budget);
                if (mem[off]) end = pc + 1;
            } else if (ip->kind == LOOP_SCAN) {
                /* [>] / [<] 等搜索：只跨过已访问区间中完整的迭代。 */
                int64_t d = ip[1].v;
                uint64_t iteration = 1 + (uint64_t)(d < 0 ? -d : d);
                cost = 1;
                while (a + d >= amin && a + d <= amax && cost + iteration <= budget) {
                    a += d;
                    off = (size_t)(a - lo);
                    cost += iteration;
                    if (mem[off] == 0) break;
                }
                if (mem[off] != 0) end = pc + 1;
            }
            if (cost) {
                pc = end;
            } else {
                ++pc;
                cost = 1;
            }
            break;
        }
        case OP_JNZ:
            if (mem[off] != 0) {
                size_t open = (size_t)ip->v - 1;
                size_t count = pc + 1 - open;
                if (chunks.items != NULL && pending == NULL)
                    jit_chunks_touch(&chunks, ops, n_ops, open + 1, cfg->fold, &cache);
                if (count >= 12 && count <= LOOP_MAX_OPS &&
                    ops[open].kind == LOOP_NORMAL && cfg->fold) {
                    prepare_cache(&cache, ops + open, count);
                }
                if (ops[open].kind == LOOP_CACHED) {
                    const LoopShape *shape = &cache->shapes[ops[open].aux];
                    if (shape->byte_loop.kind != BYTE_LOOP_NONE &&
                        shape->low >= amin - a && shape->high <= amax - a) {
                        /* The back edge skips the opening bracket. Its one
                         * command replaces the entry counted by the helper. */
                        uint64_t tail = run_byte_loop(&shape->byte_loop, mem + off,
                                                      max_steps - steps);
                        if (tail) {
                            ++pc;
                            cost = tail;
                            break;
                        }
                    }
                } else if (ops[open].kind == LOOP_WALK && steps < max_steps) {
                    cost = run_walk_loop(&cache->shapes[ops[open].aux].walk, mem, &off, &a,
                                         amin, amax, max_steps - steps);
                    pc = mem[off] ? open + 1 : pc + 1;
                    break;
                }
                pc = open + 1;
            } else {
                ++pc;
                if (pc == pending_end) {
                    pending->output = loop_cells(pending->shape, mem + off);
                    pending->steps = steps + 1 - pending->steps;
                    pending = NULL;
                    pending_end = 0;
                }
            }
            break;
        default:
            fprintf(stderr, "[bf_run] error: corrupt opcode %u at op #%llu\n",
                    (unsigned)ip->op, (unsigned long long)pc);
            st->stop = STOP_TAPE;
            goto fast_stop;
        }
        dispatched++;
        if (max_steps != UINT64_MAX && cost > max_steps - steps) {
            steps = max_steps;
            st->stop = STOP_LIMIT;
            goto fast_stop;
        }
        steps += cost;
    }
    st->stop = STOP_NORMAL;

fast_stop:
    st->jit_chunks = chunks.compiled + (native.entries != NULL ? 1u : 0u);
    st->jit_code_bytes = chunks.code_bytes + native.code_size;
    st->jit_entries = jit_entries;
    jit_chunks_destroy(&chunks);
    free(cache);
    jit_program_destroy(&native);
    st->steps = steps;
    st->dispatched = dispatched;
    st->min_addr = amin;
    st->max_addr = amax;
    st->run_seconds = now_seconds() - t0;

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

static int run_program(const Config *cfg, Op *ops, size_t n_ops, Tape *tape,
                       OutBuf *ob, FILE *in, RunStats *st, Snapper *snap,
                       PixelView *pix, Heat *prof)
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
    uint64_t wops = 0; /* 已执行的磁带写操作（+ - , 的字符数） */
    uint64_t max_steps = (cfg->max_steps == 0) ? UINT64_MAX : cfg->max_steps;
    /*
     * 热力图计数数组的本地缓存。热循环里的 `*cp` / `mem[off]` 写是
     * unsigned char 左值，编译器会认为它可能改写 prof 指向的结构体，
     * 因此每次操作都从结构体重新加载字段。把数组指针与 lo 提到局部变量
     * 后，整个热循环都放在寄存器里；只有极少数扩容点需要刷新。
     */
    uint64_t *h_op_exec = NULL;
    uint64_t *h_acc = NULL;
    uint64_t *h_ptr = NULL;
    uint64_t *h_pdiff = NULL;
    int64_t h_lo = 0;
    int rc = 0;
    LinuxIO linux_io;

    if (cfg->linux_syscalls) linux_io_init(&linux_io, cfg->trace_syscalls);
    if (snap == NULL && pix == NULL && prof == NULL) {
        rc = run_program_fast(cfg, ops, n_ops, tape, ob, in, st,
                              cfg->linux_syscalls ? &linux_io : NULL);
        if (cfg->linux_syscalls) {
            st->guest_exited = linux_io.exited;
            st->guest_status = linux_io.exit_status;
            linux_io_close(&linux_io);
        }
        return rc;
    }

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

    if (prof != NULL && (prof->want_mem || prof->want_ptr)) {
        if (heat_grow(prof, 0) != 0) {
            st->stop = STOP_HEAT;
            return 1;
        }
    }
    if (prof != NULL) {
        h_op_exec = prof->op_exec;
        h_acc = prof->acc;
        h_ptr = prof->ptr;
        h_pdiff = prof->pdiff;
        h_lo = prof->lo;
    }

    t0 = now_seconds();

#define HEAT_OP()                                                                 \
    do {                                                                          \
        if (h_op_exec != NULL) {                                                  \
            h_op_exec[pc]++;                                                      \
        }                                                                         \
    } while (0)
#define HEAT_TOUCH(n)                                                             \
    do {                                                                          \
        if (h_acc != NULL || h_ptr != NULL) {                                     \
            size_t hi_ = (size_t)(a - h_lo);                                      \
            if (h_acc != NULL) {                                                  \
                h_acc[hi_] += (n);                                                \
            }                                                                     \
            if (h_ptr != NULL) {                                                  \
                h_ptr[hi_] += (n);                                                \
            }                                                                     \
        }                                                                         \
    } while (0)

    /*
     * 快照触发点：磁带写操作计数到达 snap->next_at 时拍一张。
     *
     * 对单个写操作（','）够用；对折叠的 + / - 不够 —— 一个 `+`×3000 是原子
     * 计数的，只在操作结束后检查就会一步跨过 3 个阈值，只留下 1 张快照，
     * 与 --no-fold 的 3 张不一致。因此 OP_ADD 自己按边界切段（见下），
     * 这里只服务 OP_IN。
     */
#define SNAP_CHECK()                                                              \
    do {                                                                          \
        if (snap != NULL && snap->every != 0 && wops >= snap->next_at) {           \
            if (snap_take(snap, mem, cap, lo, amin, amax, steps, wops) != 0) {     \
                st->stop = STOP_SNAP;                                             \
                goto stop_loop;                                                   \
            }                                                                     \
        }                                                                         \
    } while (0)

    /*
     * 像素刷新。与快照不同，这里**允许跳帧**：一个折叠操作跨过多个刷新点时
     * 只画最后那一帧，然后把目标推到当前计数之后。否则 `+`×5000000 会让程序
     * 停在画图上一动不动 —— 而画图本来就已经是最慢的部分了。
     */
#define PIX_CHECK()                                                               \
    do {                                                                          \
        if (pix != NULL && pix->every != 0 && wops >= pix->next_at) {              \
            pixel_render(pix, mem, cap, lo, 0);                              \
            if (wops > UINT64_MAX - pix->every) {                                  \
                pix->next_at = UINT64_MAX;                                         \
            } else {                                                               \
                pix->next_at = wops + pix->every;                                  \
            }                                                                      \
        }                                                                         \
    } while (0)

    while (pc < n_ops) {
        const Op *ip = &ops[pc];
        switch ((int)ip->op) {
        case OP_ADD: {
            unsigned char *cp = mem + off;
            uint64_t cnt = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : (int64_t)ip->v);
            /*
             * 注意用 `cnt >= next_at - wops` 而不是 `wops + cnt >= next_at`：
             * 后者在 wops 接近 UINT64_MAX 时会回绕成错误的「未越界」。
             * 这里依赖不变量 wops <= next_at（每次拍完才推进 next_at），
             * 所以减法不会下溢。
             */
            if (snap != NULL && snap->every != 0 && cnt >= snap->next_at - wops) {
                /*
                 * 跨过快照边界：按边界切段累加。
                 *
                 * 每段结束后磁带恰好等于「朴素解释器执行到该字符」的状态，
                 * 于是快照内容与折叠方式无关。段的步数 == 段的写操作数
                 * （每个 + / - 字符既是 1 步也是 1 次写），所以 steps 与
                 * wops 同步推进，无需额外换算。
                 *
                 * --max-steps 的粒度仍然是**整个折叠操作**（见文件头第二节），
                 * 所以这里不中途检查，等整段加完再由下面的统一检查处理 ——
                 * 否则「拍不拍快照」会改变中止点上的磁带内容。
                 */
                int64_t dir = (ip->v < 0) ? -1 : 1;
                uint64_t remain = cnt;
                while (remain > 0) {
                    uint64_t room = snap->next_at - wops; /* 恒 >= 1 */
                    uint64_t chunk = (remain < room) ? remain : room;
                    *cp = (unsigned char)((unsigned)*cp +
                                          (unsigned)(dir * (int64_t)chunk));
                    steps += chunk;
                    wops += chunk;
                    remain -= chunk;
                    if (wops == snap->next_at) {
                        /*
                         * 已经越过 --max-steps 的话就别拍了：中止后的步数会被
                         * 夹紧到上限，而这张快照标注的 steps 会大于上限，索引
                         * 自相矛盾。跳过它，保证磁盘上的快照都落在预算之内。
                         */
                        if (steps <= max_steps &&
                            snap_take(snap, mem, cap, lo, amin, amax, steps, wops) !=
                                0) {
                            st->stop = STOP_SNAP;
                            goto stop_loop;
                        }
                    }
                }
            } else {
                *cp = (unsigned char)((unsigned)*cp + (unsigned)ip->v);
                steps += cnt;
                wops += cnt;
            }
            if (prof != NULL) {
                HEAT_OP();
                HEAT_TOUCH(cnt);
            }
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            PIX_CHECK();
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
            if (prof != NULL) {
                if (prof->want_mem || prof->want_ptr) {
                    if (prof->cap == 0 || na < prof->lo ||
                        na >= prof->lo + (int64_t)prof->cap) {
                        if (heat_grow(prof, na) != 0) {
                            st->stop = STOP_HEAT;
                            goto stop_loop;
                        }
                        h_op_exec = prof->op_exec;
                        h_acc = prof->acc;
                        h_ptr = prof->ptr;
                        h_pdiff = prof->pdiff;
                        h_lo = prof->lo;
                    }
                }
                HEAT_OP();
                if (h_pdiff != NULL && na != a) {
                    int64_t l = (na > a) ? (a + 1) : na;
                    int64_t r = (na > a) ? na : (a - 1);
                    h_pdiff[(size_t)(l - h_lo)] += 1;
                    h_pdiff[(size_t)(r + 1 - h_lo)] -= 1;
                }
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
            if (cfg->linux_syscalls) {
                if (linux_io_out(&linux_io, ob, in, mem[off]) != 0) {
                    st->stop = STOP_IO;
                    goto stop_loop;
                }
            } else {
                if (ob->len == IO_BUF_SIZE && ob_flush(ob) != 0) {
                    st->stop = STOP_IO;
                    goto stop_loop;
                }
                ob->buf[ob->len++] = mem[off];
                ob->total++;
            }
            if (prof != NULL) {
                HEAT_OP();
                HEAT_TOUCH(1);
            }
            steps++;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            break;
        case OP_IN: {
            /*
             * 用 pixel_getc 而不是 ib_getc：开窗口时它会走后台读线程，
             * 等输入期间继续泵消息，窗口不会变成「未响应」。
             * 没开窗口时它内部直接退回 ib_getc，行为完全不变。
             */
            /* A BF input can block. Publish pending output before waiting,
               including prompts without a newline and redirected stdout. */
            if (ob->len && ob_flush(ob) != 0) {
                st->stop = STOP_IO;
                goto stop_loop;
            }
            int ch = cfg->linux_syscalls && linux_io.reply_pos < linux_io.reply_len
                         ? (unsigned char)linux_io.reply[linux_io.reply_pos++]
                         : pixel_getc(pix, in);
            mem[off] = (unsigned char)((ch < 0) ? 0 : ch);
            if (prof != NULL) {
                HEAT_OP();
                HEAT_TOUCH(1);
            }
            steps++;
            dispatched++;
            wops++; /* ',' 写当前单元，算一个磁带写操作 */
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto stop_loop;
            }
            SNAP_CHECK();
            PIX_CHECK();
            break;
        }
        case OP_JZ:
            /* 像素视图必须逐操作执行：快速路径把整个循环折叠成一次
               派发，跳过了中间的磁带状态，画面上就看不到循环内部的演化。
               热力图不需要禁用：heat_note_transfer 会把折叠结果等价展开成
               逐操作计数，既精确又保留这条最重要的性能快速路径。 */
            if (snap == NULL && pix == NULL && mem[off] != 0 &&
                (ip->kind == LOOP_CLEAR || ip->kind == LOOP_LINEAR ||
                 ip->kind == LOOP_EVEN || ip->kind == LOOP_WIDE)) {
                unsigned loop_n = loop_iterations(ip, mem[off]);
                uint64_t cost = 0;
                if (ip->kind == LOOP_WIDE) {
                    cost = wide_transfer(ip, (size_t)ip->v - pc, mem + off,
                                         amin - a, amax - a, max_steps - steps, loop_n);
                } else if (loop_n && a - ip[1].aux >= amin && a + ip[2].aux <= amax &&
                           1u + loop_n * ip->aux <= max_steps - steps) {
                    cost = 1u + loop_n * ip->aux;
                    add_targets(ip, mem + off, loop_n);
                    mem[off] = 0;
                }
                if (cost) {
                    if (prof != NULL) {
                        heat_note_transfer(prof, ip, pc, (size_t)ip->v - pc, a,
                                           (uint64_t)loop_n);
                    }
                    steps += cost;
                    dispatched++;
                    pc = (size_t)ip->v;
                    break;
                }
            }
            /* '[' ：单元为 0 就跳到匹配 ']' 之后 */
            if (prof != NULL) {
                HEAT_OP();
                HEAT_TOUCH(1);
            }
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
            if (prof != NULL) {
                HEAT_OP();
                HEAT_TOUCH(1);
            }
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
    if (cfg->linux_syscalls) {
        st->guest_exited = linux_io.exited;
        st->guest_status = linux_io.exit_status;
        linux_io_close(&linux_io);
    }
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
    st->snapshots = (snap != NULL) ? snap->count : 0;
    st->pixel_frames = (pix != NULL) ? pix->frames : 0;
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
    } else if (st->stop == STOP_SNAP) {
        fprintf(stderr,
                "[bf_run] error: tape snapshot failed after %llu snapshot(s) "
                "(--snapshot-dir '%s')\n",
                (unsigned long long)snap->count, snap->dir);
        rc = 1;
    } else if (st->stop == STOP_HEAT) {
        rc = 1; /* 具体原因已由 heat_grow 打印 */
    } else if (st->stop == STOP_TAPE) {
        rc = 1;
    }
    return rc;
}

