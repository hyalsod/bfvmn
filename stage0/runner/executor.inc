/* ==========================================================================
 * 12. 解释执行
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
    int dec_seen = 0;
    if (count < 3 || count > 12 ||
        !((ip[1].op == OP_ADD && ip[1].v == -1) ||
          (ip[count - 2].op == OP_ADD && ip[count - 2].v == -1)))
        return 0;
    for (size_t j = 1; j < count - 1; ++j) {
        int64_t v = ip[j].v;
        if (ip[j].op == OP_MOVE) {
            pos += v;
            if (pos < left || pos > right) return 0;
        } else if (ip[j].op == OP_ADD) {
            if (pos == 0) {
                if (v != -1 || dec_seen) return 0;
                dec_seen = 1;
            }
        } else {
            return 0;
        }
        cost += (uint64_t)(v < 0 ? -v : v);
    }
    cost = 1 + n * cost;
    if (!dec_seen || pos != 0 || cost > budget) return 0;
    pos = 0;
    for (size_t j = 1; j < count - 1; ++j) {
        if (ip[j].op == OP_MOVE) pos += ip[j].v;
        else if (pos != 0) cell[pos] += n * (unsigned)ip[j].v;
    }
    *cell = 0;
    return cost;
}

/*
 * 常规 BF 程序的专用执行循环。
 *
 * 绝大多数运行只需要折叠、磁带、标准输入输出和步数统计。把这些运行
 * 从通用循环中分出来，可以让编译器看到更短的控制流，也避免每条指令
 * 都检查快照、像素、热力图和 Linux syscall 的状态。带有这些功能的运行
 * 仍然使用下面的完整循环，语义和统计口径保持一致。
 */
static int run_program_fast(const Config *cfg, const Op *ops, size_t n_ops,
                            Tape *tape, OutBuf *ob, FILE *in, RunStats *st)
{
    double t0;
    size_t pc = 0;
    int64_t a = 0;
    size_t off;
    unsigned char *mem;
    size_t cap;
    int64_t lo;
    int64_t amin = 0;
    int64_t amax = 0;
    uint64_t steps = 0;
    uint64_t dispatched = 0;
    uint64_t max_steps = cfg->max_steps == 0 ? UINT64_MAX : cfg->max_steps;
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
    cap = tape->cap;
    lo = tape->lo;
    off = (size_t)(0 - lo);
    t0 = now_seconds();

    while (pc < n_ops) {
        const Op *ip = &ops[pc];
        switch ((int)ip->op) {
        case OP_ADD: {
            uint64_t count = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : ip->v);
            mem[off] = (unsigned char)((unsigned)mem[off] + (unsigned)ip->v);
            steps += count;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto fast_stop;
            }
            break;
        }
        case OP_MOVE: {
            int64_t na = a + (int64_t)ip->v;
            uint64_t count = (uint64_t)(ip->v < 0 ? -(int64_t)ip->v : ip->v);
            if (na < 0 && !cfg->allow_negative) {
                fprintf(stderr,
                        "[bf_run] error: data pointer moved below address 0 "
                        "(op #%llu, address %lld); use --allow-negative to permit it\n",
                        (unsigned long long)pc, (long long)a);
                st->stop = STOP_TAPE;
                goto fast_stop;
            }
            off = (size_t)(na - lo);
            if (off >= cap) {
                tape->mem = mem;
                tape->cap = cap;
                tape->lo = lo;
                if (tape_ensure(tape, na, amin, amax) != 0) {
                    st->stop = STOP_TAPE;
                    goto fast_stop;
                }
                mem = tape->mem;
                cap = tape->cap;
                lo = tape->lo;
                off = (size_t)(na - lo);
            }
            a = na;
            if (a < amin) amin = a;
            if (a > amax) amax = a;
            steps += count;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto fast_stop;
            }
            break;
        }
        case OP_OUT:
            if (ob->len == IO_BUF_SIZE && ob_flush(ob) != 0) {
                st->stop = STOP_IO;
                goto fast_stop;
            }
            ob->buf[ob->len++] = mem[off];
            ob->total++;
            steps++;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto fast_stop;
            }
            break;
        case OP_IN: {
            int ch;
            if (ob->len && ob_flush(ob) != 0) {
                st->stop = STOP_IO;
                goto fast_stop;
            }
            ch = ib_getc(in);
            mem[off] = (unsigned char)(ch < 0 ? 0 : ch);
            steps++;
            dispatched++;
            pc++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto fast_stop;
            }
            break;
        }
        case OP_JZ:
            if (cfg->fold && ip->pad[0] && mem[off] > 1) {
                uint64_t count = transfer_loop(ip, (size_t)ip->v - pc, mem + off,
                                               amin - a, amax - a,
                                               max_steps - steps);
                if (count != 0) {
                    steps += count;
                    dispatched++;
                    pc = (size_t)ip->v;
                    break;
                }
            }
            pc = mem[off] == 0 ? (size_t)ip->v : pc + 1;
            steps++;
            dispatched++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto fast_stop;
            }
            break;
        case OP_JNZ:
            pc = mem[off] != 0 ? (size_t)ip->v : pc + 1;
            steps++;
            dispatched++;
            if (steps > max_steps) {
                st->stop = STOP_LIMIT;
                goto fast_stop;
            }
            break;
        default:
            fprintf(stderr, "[bf_run] error: corrupt opcode %u at op #%llu\n",
                    (unsigned)ip->op, (unsigned long long)pc);
            st->stop = STOP_TAPE;
            goto fast_stop;
        }
    }
    st->stop = STOP_NORMAL;

fast_stop:
    if (steps > max_steps) steps = max_steps;
    st->steps = steps;
    st->dispatched = dispatched;
    st->min_addr = amin;
    st->max_addr = amax;
    tape->mem = mem;
    tape->cap = cap;
    tape->lo = lo;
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

static int run_program(const Config *cfg, const Op *ops, size_t n_ops, Tape *tape,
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

    if (snap == NULL && pix == NULL && prof == NULL && !cfg->linux_syscalls) {
        return run_program_fast(cfg, ops, n_ops, tape, ob, in, st);
    }

    memset(st, 0, sizeof(*st));
    if (cfg->linux_syscalls) linux_io_init(&linux_io, cfg->trace_syscalls);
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
            /* 像素视图必须逐操作执行：transfer_loop 把整个循环折叠成一次
               派发，跳过了中间的磁带状态，画面上就看不到循环内部的演化。
               热力图不需要禁用：heat_note_transfer 会把折叠结果等价展开成
               逐操作计数，既精确又保留这条最重要的性能快速路径。 */
            if (cfg->fold && snap == NULL && pix == NULL && ip->pad[0] &&
                mem[off] > 1) {
                unsigned char loop_n = mem[off];
                uint64_t cost = transfer_loop(ip, (size_t)ip->v - pc, mem + off,
                                              amin - a, amax - a, max_steps - steps);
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

