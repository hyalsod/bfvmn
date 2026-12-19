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
 * 五、磁带快照（--snapshot-every / --snapshot-dir）
 * ----------------------------------------------------------------------------
 *   每执行 N 个「磁带写入操作」就把当前磁带拍一张快照，按时间顺序写进一个
 *   文件夹，用来观察程序运行过程中内存是怎么一步步长出来的。
 *
 *   一个「磁带写入操作」= 一次执行到的 `+` / `-` / `,` **字符**（与步数同一
 *   套口径，见第二节）：`+++` 记 3 个写操作，折叠成 1 个操作也一样记 3 个。
 *   因此快照节奏与 `--no-fold` 完全无关，这是刻意的 —— 快照点必须是程序的
 *   性质，而不是解释器优化的产物。
 *
 *   N 必须 >= 1000（--snapshot-every 1000 是最细的粒度）。太细的间隔会让
 *   磁盘 IO 淹没执行本身，也几乎不会有人要每 10 次写就存一份几 MB 的磁带。
 *
 *   快照点与折叠**完全无关**：一个折叠操作（例如 `+` × 3000）跨过若干个 N 的
 *   整数倍时，会被**按边界切开**，逐段写入，每到一个整数倍就拍一张。因此在
 *   `--snapshot-every 1000` 下，`+`×3000 与 `--no-fold` 的 3000 个单步 `+` 都
 *   给出完全相同的 3 张快照（分别在 write_ops = 1000 / 2000 / 3000 处）。
 *   分裂只发生在跨边界的那一个操作上，其余操作仍走原来的整块快路径。
 *
 *   文件夹内容：
 *     snapshot_00000001.bin  第 1 张快照，**裸磁带字节**，范围
 *                            [min_addr .. max_addr]（= 已被触及的区间）
 *     index.tsv              索引，每行一张：
 *                            seq  steps  write_ops  min_addr  max_addr  bytes  file
 *   文件名用 8 位零填充补足，因此按文件名字典序排就是时间顺序。裸字节格式与
 *   `--dump-tape` 完全一致，两边的解析代码可以复用。
 *   索引边写边 flush，所以即使运行被中途杀掉，已经落盘的快照仍然可读。
 *
 *   与 `--dump-tape` 的区别：后者只在退出时拍**一张**（区间为整次运行的
 *   min..max，含中间的 0 填充），是终态；快照是过程中的多张，每张的区间是
 *   **当时**已经触及的范围。
 *
 *   快照会关掉短搬运循环的快速路径（transfer_loop），因为它把整个循环折叠
 *   成一次派发、没有可插入快照的中间状态。开着快照时不走这条路径既保证
 *   快照点精确，也让「拍不拍快照」不影响磁盘上看到的磁带演化序列。
 *
 *   快照写失败（磁盘满、目录不可写等）视为致命错误：退出码 1，并在 stderr
 *   说明是哪一张、哪个路径。诊断数据静默缺失比直接失败更难查。
 *
 * ----------------------------------------------------------------------------
 * 六、像素视图（--pixel / --pixel-window / --pixel-bmp）
 * ----------------------------------------------------------------------------
 *   把磁带当成一块**标准 24 位 BMP 的像素数据区**来看：一个像素占三个连续
 *   字节，依次是 B、G、R（BMP 文件里就是这个顺序），所以
 *       `--pixel 64x32`
 *   表示 64 列 × 32 行 = 2048 个像素，消耗 2048 × 3 = 6144 个磁带单元，
 *   正好是 BMP 的像素数组大小，**不含那 54 字节文件头**（头部由本工具生成）。
 *   像素按行优先排列：像素 (col,row) = 地址 base + (row*cols + col)*3。
 *
 *   这是**彩色**视图，不是灰度：磁带里三个字节直接决定一个像素的蓝、绿、红，
 *   画面上看到的就是数据本身的样子，没有被映射或压缩过。
 *
 *   两种看法可以任意组合，两者渲染的是同一幅图：
 *     --pixel-window     Windows 下开一个独立窗口实时显示（可放大、可拖动缩放）
 *     --pixel-bmp FILE   退出时把当前状态写成标准 24 位 BMP，用看图软件看
 *
 *   `--pixel-every N` 控制刷新间隔（磁带写操作数，默认 1000000）。
 *
 *   关于「性能可能会很差」：确实。每一帧都要重新扫一遍磁带并重绘，所以刷新
 *   越密、窗口越大越慢。成本来自两处：窗口消息泵与位图缩放。默认 100 万写
 *   操作刷新一次，是「看得见变化」与「跑得动」之间的折中。
 *
 *   与快照（第五节）的关键差别：**像素视图允许跳帧**。快照是诊断数据，必须
 *   严格落在 N 的整数倍上；而一个折叠操作（例如 `+`×5000000）会跨过几千个
 *   刷新点，若每帧都真渲染，程序基本就停在画图上了。所以这里每个操作最多
 *   刷新一次，然后把目标推到当前计数之后 —— 中间那些帧被有意丢掉。
 *
 *   地址映射：像素 0 对应磁带地址 `--pixel-base`（默认 0），行优先递增。
 *   落在磁带分配区之外的字节按 0 处理（对应颜色分量全灭），所以「还没长出来
 *   的内存」和「值为 0 的内存」都是黑 —— 这是数据本身的样貌，不是 bug。
 *
 *   窗口是**可放大、可拖动缩放**的：位图数据始终是原始 W x H，显示时按整数倍
 *   最近邻放大（1 个磁带像素 = scale x scale 个屏幕方格），所以放大后是干净的
 *   色块，不会因插值把相邻单元的颜色搅在一起。拖动窗口边框会自动重新铺满；
 *   滚轮或 +/- 手动调倍数，F 回到自动铺满。默认打开时就会自动选一个让画面
 *   足够大的倍数 —— 磁带像素往往只有几十乘几十，1:1 显示根本看不清。
 *
 *   **等输入时窗口不会假死**。`,` 的阻塞读在主线程上会让消息循环停摆，几秒后
 *   窗口就被系统判定「未响应」而刷白。所以开窗口时读操作被挪到后台线程：主
 *   线程发请求后用 MsgWaitForMultipleObjects 等结果，等的过程里照常处理消息、
 *   重绘、响应缩放。程序卡在等输入时窗口依然是活的（EOF 时照样写入 0 并继续）。
 *
 *   BMP 用最兼容的布局：24 位、自底向上（正 biHeight）、行按 4 字节对齐。
 *   终端逐字符渲染已移除：颜色在多数控制台里不可靠，且分辨率太低，实际没法看。
 *
 * ----------------------------------------------------------------------------
 * 六B、热力图（--heatmap-code / --heatmap-mem / --heatmap-ptr）
 * ----------------------------------------------------------------------------
 *   三项可选统计，只在显式给出对应选项时才分配计数数组并在热循环里记数，
 *   关闭时热循环不付出任何计数成本（代价是每步多一次可预测的指针判空）。
 *
 *     --heatmap-code FILE   代码执行次数：每个**原始 BF 指令字符**执行几次
 *     --heatmap-mem  FILE   内存访问次数：每个磁带地址被 + - . , [ ] 访问几次
 *     --heatmap-ptr  FILE   指针热力：每一步执行后数据指针落在哪个地址
 *     --heatmap-data FILE   上述已启用统计的原始计数 TSV（供精确分析/测试）
 *     --heatmap             一键启用三项；默认目录 <程序名>_heatmap/
 *                           （code.bmp / memory.bmp / pointer.bmp）
 *
 *   计数口径与折叠无关（与步数、快照同一条原则）：
 *     - 折叠操作 `+`×N 执行一次 == N 个原始字符各执行一次：代码热力展开为
 *       N 个字符同计数，内存访问记 N 次，指针驻留记 N 步；
 *     - 折叠移动 `>`×N 的 N 步依次落在 N 个相邻目的地址上，用差分数组
 *       一次区间加完成，既保持 O(1) 又与 --no-fold 逐位一致；
 *     - 指针热力统计「每一步之后指针所在地址」（移动记目的地，非移动记当前
 *       地址），所有地址的计数之和恒等于总步数；内存访问只统计读写单元的
 *       指令，`>` `<` 不算访问。
 *   `--max-steps` 中止时最后跨过上限的折叠操作按实际执行计入，与磁带状态一致。
 *
 *   性能：开启热力图**不会关闭**短搬运循环快速路径 transfer_loop。heat_note_transfer
 *   用闭式公式把一次折叠循环等价展开（`[` 执行 1 次；循环体各操作与 `]` 各执行
 *   n 次；ADD 的 n*|v| 次访问/驻留按地址累加；MOVE 的 n 步用差分数组区间加），
 *   所以既与逐操作执行逐位一致，又不需要重放几十亿次循环体。热循环里把计数数组
 *   指针与 lo 缓存在局部变量中（避免 unsigned char 写迫使编译器反复重载结构体
 *   字段），并按启用的统计组合分派到无判空循环。
 *
 *   输出为 24 位 BMP：按行主序排列成网格，每行 --heatmap-width 格；未指定时
 *   自动取 ceil(sqrt(格数)) 使图片大概呈正方形（最后一行不足补纯黑）。颜色用 log(计数+1) 归一化到 0..1024 后
 *   查暖色渐变（黑 -> 紫 -> 品红 -> 红 -> 橙 -> 近白），全整数运算不依赖数学库。
 *   代码热力图按折叠操作数组反向流式展开，O(1) 额外内存，不需要逐命令数组。
 *   内存/指针热力只画 [min_addr..max_addr] 已触及区间，地址可为负。
 *
 * ----------------------------------------------------------------------------
 * 六、压缩程序文件（.bfc）
 * ----------------------------------------------------------------------------
 *   bf_run 能直接执行**压缩后的 BF 文件**。按内容识别（魔数 + 版本），不看
 *   扩展名，约定扩展名 `.bfc`。
 *
 *   格式就是「整份 BF 文本过一次 LZMA（7-Zip 的 LZMA1）」，没有中间编码层：
 *
 *     +--------------------------------------------------------------+
 *     | 文件头（24 字节）                                              |
 *     |   0..3   'B' 'F' 'C' 0x04    魔数 + 版本                        |
 *     |   4..7   u32 保留（全 0）                                       |
 *     |   8..15  u64 原始字节数（LE）  解压后的 BF 文本长度，用于校验      |
 *     |   16..20 LZMA 属性（5 字节）  1 字节 lc/lp/pb + u32 字典大小     |
 *     |   21..23 保留（全 0）                                           |
 *     +--------------------------------------------------------------+
 *     | LZMA1 裸流（无 13 字节 .lzma 头，带结束标记；长度由头部给）       |
 *     +--------------------------------------------------------------+
 *
 *   LZMA 是 7-Zip 的核心压缩算法，压缩率比 LZ4 高：md5 的 BF 文本
 *   （76,544,422 字节）压到约 161 KB（0.211%），而 LZ4 约 1.3%。编码端
 *   在 Python 侧用标准库 lzma（FORMAT_RAW + FILTER_LZMA1，preset 3、
 *   1 MiB 字典，流式写入）；解码端是随仓库的 7-Zip LZMA SDK LzmaDec.c
 *   （Public domain，见 stage0/lzma/），同样只解不压。
 *
 *   文件头第 8..16 字节记录原始长度，解码时要求 LZMA 流正常读到结束标记且
 *   产出长度与之一致，否则报「文件损坏」。没有这道校验，一个被截断的 .bfc
 *   会「正常结束」，然后因为 '[' 等不到 ']' 而被报成「括号不配对」——
 *   把文件损坏误判成程序写错，最容易让人查错方向。
 *
 *   解压得到的就是原始 BF 文本，之后走与 `.bf` 完全相同的解析路径。步数口径
 *   一如既往按原始指令字符计，与是否压缩无关（`--no-fold` 也一样）。
 *
 *   `--check` 对 `.bfc` 同样可用：完整走一遍解析与括号校验，报告指令数、
 *   折叠操作数与最大括号深度，但不执行。
 *
 * ----------------------------------------------------------------------------
 * 七、已知限制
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
 * 七、构建与用法
 * ----------------------------------------------------------------------------
 *   gcc -std=c99 -O2 -Wall -Wextra -o bf_run stage0/bf_run.c
 *   bf_run hello.bf
 *   bf_run --max-steps 1000000 --stats-json big.bf input.bin
 *   bf_run --check huge.bf          # 只解析校验，不执行
 *   bf_run --snapshot-every 100000 --snapshot-dir snaps prog.bf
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
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>

/* LZMA 解压（只解不压：.bfc 由 Python 侧生成）。
   源码是 7-Zip 的 LZMA SDK（Public domain），放在 stage0/lzma/。 */
#include "lzma/LzmaDec.h"

#ifdef _WIN32
/* 只取需要的 Windows API，并禁用 min/max 宏以免污染代码 */
#define WIN32_LEAN_AND_MEAN 1
#ifndef NOMINMAX
#define NOMINMAX 1
#endif
#include <direct.h>
#include <fcntl.h>
#include <io.h>
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#else
#include <fcntl.h>
#include <sys/mman.h>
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
    uint8_t pad[3]; /* 显式补齐到 8 字节（只为布局稳定，不读不写语义） */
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
            if (op_len != NULL) {
                op_len[o] = 1;
            }
            o++;
            last = 0;
            run_len = 0;
        } else if (c == ',') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_IN;
            if (op_len != NULL) {
                op_len[o] = 1;
            }
            o++;
            last = 0;
            run_len = 0;
        } else if (c == '[') {
            ops[o].v = 0;
            ops[o].op = (uint8_t)OP_JZ;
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
            if (op_len != NULL) {
                op_len[o] = 1;
            }
            ops[open].v = (int32_t)(o + 1);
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

/* ==========================================================================
 * 6. 磁带（双向可增长、零初始化）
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
 * 7. 带缓冲的输出 / 输入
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

#include "linux_syscalls.h"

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

typedef struct {
    int cols;       /* 宽（像素） */
    int rows;       /* 高（像素） */
    int64_t base;   /* 像素 0 对应的磁带地址 */
    const char *bmp_path; /* 非 NULL 时退出时写 BMP */
    uint64_t every;       /* 刷新间隔（磁带写操作数） */
    uint64_t next_at;     /* 下一次刷新阈值 */
    uint64_t frames;      /* 已渲染帧数 */
    int window;           /* 开窗口 */
    unsigned char *prev;  /* 上一帧的像素值，用来跳过没有变化的帧 */
#ifdef _WIN32
    HWND hwnd;      /* 窗口句柄；NULL 表示还没建 */
    HDC hdc;        /* 窗口 DC */
    HBITMAP dib;    /* DIB 位图（原始 cols x rows，不缩放） */
    void *dib_bits; /* DIB 像素地址（32bpp，自顶向下） */
    int scale;      /* 当前整数放大倍数（滚轮 / +/- 调整） */
    int fit;        /* 1 = 自动铺满窗口（拖动改变大小时跟随） */
    int span_w;     /* 最近一次绘制的源区域宽（像素），供鼠标定位用 */
    int span_h;     /* 最近一次绘制的源区域高 */
    int off_x;      /* 源区域在客户区中的左上角偏移 */
    int off_y;
    int pressed_quit; /* 用户关窗口 */
    /*
     * 输入线程：`,` 的阻塞读在这里做。
     *
     * 主线程如果直接 fgetc 就会被挂住，消息循环随之停摆，窗口几秒后就被系统
     * 判定「未响应」并刷成白屏。所以把读操作挪到后台线程，主线程用
     * MsgWaitForMultipleObjects 等它 —— 等的同时继续抽消息、照常重绘。
     *
     * 每次请求只读一个字节：线程保持存活，用事件对象做双向握手。
     */
    HANDLE in_thread;    /* 读线程句柄；NULL 表示未启动 */
    HANDLE in_req;       /* 主线程 -> 读线程：该读了 */
    HANDLE in_done;      /* 读线程 -> 主线程：读完了 */
    int in_result;       /* 读到的字节，或 -1 = EOF/错误 */
    int in_stop;         /* 通知线程退出 */
    FILE *in_file;       /* 从哪个流读（只给线程用） */
#endif
} PixelView;

/* 解析 "WxH"（也接受大写 X）。成功返回 0，并把尺寸写进 pw/ph。 */
static int parse_pixel_geometry(const char *s, int *pw, int *ph)
{
    long w = 0;
    long h = 0;
    char sep = 0;

    /* %n 不可靠（C99 里允许实现不支持），手工解析更稳 */
    if (sscanf(s, "%ld%c%ld", &w, &sep, &h) != 3) {
        return -1;
    }
    if (sep != 'x' && sep != 'X' && sep != '*') {
        return -1;
    }
    if (w < 1 || h < 1) {
        return -1;
    }
    if (w > 100000 || h > 100000) {
        return -1;
    }
    *pw = (int)w;
    *ph = (int)h;
    return 0;
}

/*
 * 取 (col,row) 这个像素的 BGR 三原色。
 *
 * 按标准 24 位 BMP 的语义读磁带：一个像素占**三个连续字节**，顺序是
 * B、G、R（BMP 文件里就是这个顺序），所以像素 i 对应磁带地址
 *     base + i*3 + 0 → B
 *     base + i*3 + 1 → G
 *     base + i*3 + 2 → R
 * 像素按行优先排列（i = row*cols + col），于是整块磁带就是一张
 * 宽 cols、高 rows 的彩色位图 —— 正是 BMP 像素数据区的样子。
 *
 * 落在磁带分配区之外的字节一律当 0（对应颜色分量为 0）。
 */
static void pixel_rgb(const PixelView *pv, const unsigned char *mem, size_t cap,
                      int64_t lo, int col, int row, unsigned char *b,
                      unsigned char *g, unsigned char *r)
{
    int64_t idx = (int64_t)row * (int64_t)pv->cols + (int64_t)col;
    int64_t addr = pv->base + idx * 3;

    *b = 0;
    *g = 0;
    *r = 0;
    if (addr + 2 < lo) {
        return;
    }
    if (addr >= lo + (int64_t)cap) {
        return;
    }
    /* 逐字节判边界：区间边缘可能只覆盖到三元组的一部分 */
    if (addr >= lo && addr < lo + (int64_t)cap) {
        *b = mem[(size_t)(addr - lo)];
    }
    if (addr + 1 >= lo && addr + 1 < lo + (int64_t)cap) {
        *g = mem[(size_t)(addr + 1 - lo)];
    }
    if (addr + 2 >= lo && addr + 2 < lo + (int64_t)cap) {
        *r = mem[(size_t)(addr + 2 - lo)];
    }
}

/* --------------------------------------------------------------------------
 * BMP 输出：标准 24 位、自底向上、行 4 字节对齐
 * -------------------------------------------------------------------------- */

/* 写 BMP 头（54 字节）；成功 0，失败 -1 */
static int bmp_write_header(FILE *f, int w, int h)
{
    unsigned char hd[54];
    uint32_t row_bytes = (uint32_t)((w * 3 + 3) & ~3);
    uint32_t img_bytes = row_bytes * (uint32_t)h;
    uint32_t file_bytes = 54u + img_bytes;
    int i;

    memset(hd, 0, sizeof(hd));
    hd[0] = 'B';
    hd[1] = 'M';
    /* 小端写入 */
    for (i = 0; i < 4; i++) {
        hd[2 + i] = (unsigned char)((file_bytes >> (8 * i)) & 0xFF);
    }
    /* 保留字段 6..9 为 0；像素数据偏移 54 */
    hd[10] = 54;
    hd[14] = 40; /* biSize = 40 (BITMAPINFOHEADER) */
    hd[18] = (unsigned char)(w & 0xFF);
    hd[19] = (unsigned char)((w >> 8) & 0xFF);
    hd[20] = (unsigned char)((w >> 16) & 0xFF);
    hd[21] = (unsigned char)((w >> 24) & 0xFF);
    hd[22] = (unsigned char)(h & 0xFF);
    hd[23] = (unsigned char)((h >> 8) & 0xFF);
    hd[24] = (unsigned char)((h >> 16) & 0xFF);
    hd[25] = (unsigned char)((h >> 24) & 0xFF);
    hd[26] = 1;  /* biPlanes */
    hd[28] = 24; /* biBitCount */
    /* 压缩方式 0 = BI_RGB */
    for (i = 0; i < 4; i++) {
        hd[34 + i] = (unsigned char)((img_bytes >> (8 * i)) & 0xFF);
    }
    /* biXPelsPerMeter / biYPelsPerMeter / biClrUsed / biClrImportant 全 0 */

    return fwrite(hd, 1, sizeof(hd), f) == sizeof(hd) ? 0 : -1;
}

/*
 * 把当前磁带写成一个 24 位 BMP。
 *
 * 像素 (col,row) 的三个颜色分量直接来自磁带上的三个连续字节（B、G、R），
 * 见 pixel_rgb。也就是说磁带就是 BMP 的像素数据区，本函数只负责补上
 * 文件头和 BMP 的排布约定（自底向上、行按 4 字节对齐）。
 *
 * 返回 0 成功；-1 失败（已打印原因）。
 */
static int pixel_write_bmp(const PixelView *pv, const unsigned char *mem, size_t cap,
                           int64_t lo, const char *path)
{
    size_t row_bytes = ((size_t)pv->cols * 3 + 3) & ~(size_t)3;
    unsigned char *row;
    FILE *f;
    int r;

    f = fopen(path, "wb");
    if (f == NULL) {
        fprintf(stderr, "[bf_run] error: cannot open --pixel-bmp file '%s': %s\n", path,
                strerror(errno));
        return -1;
    }
    if (bmp_write_header(f, pv->cols, pv->rows) != 0) {
        fprintf(stderr, "[bf_run] error: cannot write BMP header to '%s'\n", path);
        fclose(f);
        return -1;
    }

    row = (unsigned char *)xmalloc(row_bytes);
    for (r = pv->rows - 1; r >= 0; r--) { /* BMP 自底向上：倒序写行 */
        int c;
        /* 行尾补齐字节必须清零，否则某些解码器会画出彩边 */
        memset(row, 0, row_bytes);
        for (c = 0; c < pv->cols; c++) {
            unsigned char b;
            unsigned char g;
            unsigned char rr;
            pixel_rgb(pv, mem, cap, lo, c, r, &b, &g, &rr);
            /* 24 位 BMP 本身就是 BGR 顺序，直接放 */
            row[c * 3 + 0] = b;
            row[c * 3 + 1] = g;
            row[c * 3 + 2] = rr;
        }
        if (fwrite(row, 1, row_bytes, f) != row_bytes) {
            fprintf(stderr, "[bf_run] error: cannot write BMP pixels to '%s'\n", path);
            free(row);
            fclose(f);
            return -1;
        }
    }
    free(row);

    if (fclose(f) != 0) {
        fprintf(stderr, "[bf_run] error: cannot close --pixel-bmp file '%s'\n", path);
        return -1;
    }
    return 0;
}


/* --------------------------------------------------------------------------
 * Windows 窗口
 * -------------------------------------------------------------------------- */

#ifdef _WIN32

/*
 * GDI 函数用**运行时动态加载**，不靠 -lgdi32 链接。
 *
 * 原因：本项目对 bf_run.c 的构建约定是「一条 gcc 命令、零额外链接参数」
 * （见文件头第七节，测试和 compiler.py 都照此调用）。MinGW 默认只链接
 * user32，不链接 gdi32，直接调用会让 `gcc bf_run.c` 链接失败。既然窗口
 * 只是可选诊断功能，就不该让它成为整个工具的链接负担 —— 从 gdi32.dll
 * 现取现用，彻底避免改构建命令。
 */
typedef struct {
    HDC(WINAPI *CreateCompatibleDC)(HDC);
    HGDIOBJ(WINAPI *SelectObject)(HDC, HGDIOBJ);
    BOOL(WINAPI *BitBlt)(HDC, int, int, int, int, HDC, int, int, DWORD);
    BOOL(WINAPI *StretchBlt)(HDC, int, int, int, int, HDC, int, int, int, int, DWORD);
    int(WINAPI *SetStretchBltMode)(HDC, int);
    int(WINAPI *FillRect)(HDC, const RECT *, HBRUSH);
    BOOL(WINAPI *DeleteDC)(HDC);
    BOOL(WINAPI *DeleteObject)(HGDIOBJ);
    HGDIOBJ(WINAPI *GetStockObject)(int);
    HBITMAP(WINAPI *CreateDIBSection)(HDC, const BITMAPINFO *, UINT, void **, HANDLE,
                                      DWORD);
    int loaded;
} GdiApi;

static GdiApi g_gdi;

/*
 * 把 FARPROC 转成目标函数指针。
 *
 * 直接用「FARPROC → 目标类型」的强制转换会触发 -Wcast-function-type
 * （两种函数类型不兼容），而经 void* 中转是 Windows 上公认的做法：
 * 先转成对象指针再转成函数指针，绕开“函数类型不兼容”这个诊断。
 */
#define GDI_BIND(field, name)                                                     \
    do {                                                                          \
        void *raw_ = (void *)GetProcAddress(lib, name);                           \
        *(void **)(&g_gdi.field) = raw_;                                          \
    } while (0)

/* 按需加载 gdi32.dll；成功 0，失败 -1（已打印原因） */
static int gdi_load(void)
{
    HMODULE lib;

    if (g_gdi.loaded) {
        return 0;
    }
    lib = LoadLibraryA("gdi32.dll");
    if (lib == NULL) {
        fprintf(stderr, "[bf_run] error: cannot load gdi32.dll for --pixel-window\n");
        return -1;
    }
    GDI_BIND(CreateCompatibleDC, "CreateCompatibleDC");
    GDI_BIND(SelectObject, "SelectObject");
    GDI_BIND(BitBlt, "BitBlt");
    GDI_BIND(StretchBlt, "StretchBlt");
    GDI_BIND(SetStretchBltMode, "SetStretchBltMode");
    GDI_BIND(DeleteDC, "DeleteDC");
    GDI_BIND(DeleteObject, "DeleteObject");
    GDI_BIND(GetStockObject, "GetStockObject");
    GDI_BIND(CreateDIBSection, "CreateDIBSection");

    /* FillRect 在 user32.dll，不在 gdi32 —— 单独取一次 */
    {
        HMODULE u = LoadLibraryA("user32.dll");
        void *raw_;
        if (u == NULL) {
            fprintf(stderr, "[bf_run] error: cannot load user32.dll\n");
            return -1;
        }
        raw_ = (void *)GetProcAddress(u, "FillRect");
        *(void **)(&g_gdi.FillRect) = raw_;
    }

    if (g_gdi.CreateCompatibleDC == NULL || g_gdi.SelectObject == NULL ||
        g_gdi.BitBlt == NULL || g_gdi.StretchBlt == NULL ||
        g_gdi.SetStretchBltMode == NULL || g_gdi.FillRect == NULL ||
        g_gdi.DeleteDC == NULL || g_gdi.DeleteObject == NULL ||
        g_gdi.GetStockObject == NULL || g_gdi.CreateDIBSection == NULL) {
        fprintf(stderr, "[bf_run] error: gdi32.dll is missing required entry points\n");
        return -1;
    }
    g_gdi.loaded = 1;
    return 0;
}

/*
 * 计算怎么把 cols x rows 的位图铺进客户区。
 *
 * 放大用**整数倍最近邻**：磁带的 1 个像素变成屏幕上 scale x scale 个方格，
 * 不做插值 —— 位图数据只有 cols x rows 这么点，放大后每个方格就是一种颜色，
 * 这正是「看清内存长什么样」想要的效果；插值反而会把相邻单元的颜色搅在一起。
 *
 * fit=1 时取「能整块放下且不留边」的最大倍数（随拖动窗口自动跟随）；
 * fit=0 时用用户指定的 scale。两种情况下画面都居中。
 */
static void pixel_layout(const PixelView *pv, int cw, int ch, int *scale, int *off_x,
                         int *off_y, int *span_w, int *span_h)
{
    int s;

    if (cw < 1) {
        cw = 1;
    }
    if (ch < 1) {
        ch = 1;
    }

    if (pv->fit) {
        int sx = cw / (pv->cols > 0 ? pv->cols : 1);
        int sy = ch / (pv->rows > 0 ? pv->rows : 1);
        s = (sx < sy) ? sx : sy;
        if (s < PIXEL_MIN_SCALE) {
            s = PIXEL_MIN_SCALE;
        }
    } else {
        s = pv->scale;
        if (s < PIXEL_MIN_SCALE) {
            s = PIXEL_MIN_SCALE;
        }
    }
    if (s > PIXEL_MAX_SCALE) {
        s = PIXEL_MAX_SCALE;
    }

    *scale = s;
    *span_w = pv->cols * s;
    *span_h = pv->rows * s;
    /* 放不下时贴左上角，避免把内容推到看不见的地方 */
    *off_x = (*span_w < cw) ? (cw - *span_w) / 2 : 0;
    *off_y = (*span_h < ch) ? (ch - *span_h) / 2 : 0;
}

/* 把位图按整数倍放大贴到窗口上，并按客户区大小居中 */
static void pixel_window_paint(PixelView *pv)
{
    RECT rc;
    HDC memdc;
    HGDIOBJ old;
    int cw;
    int ch;
    int scale;
    int off_x;
    int off_y;
    int span_w;
    int span_h;
    HBRUSH bg;
    RECT clear;

    if (pv->hwnd == NULL || pv->hdc == NULL || pv->dib == NULL) {
        return;
    }
    GetClientRect(pv->hwnd, &rc);
    cw = rc.right - rc.left;
    ch = rc.bottom - rc.top;

    pixel_layout(pv, cw, ch, &scale, &off_x, &off_y, &span_w, &span_h);
    pv->span_w = span_w;
    pv->span_h = span_h;
    pv->off_x = off_x;
    pv->off_y = off_y;

    /* 先铺黑底：位图放不满时四周是黑边，不会留下上一帧的残影 */
    bg = (HBRUSH)g_gdi.GetStockObject(BLACK_BRUSH);
    clear.left = 0;
    clear.top = 0;
    clear.right = cw;
    clear.bottom = ch;
    FillRect(pv->hdc, &clear, bg);

    memdc = g_gdi.CreateCompatibleDC(pv->hdc);
    if (memdc != NULL) {
        old = g_gdi.SelectObject(memdc, pv->dib);
        /* COLORONCOLOR = 最近邻，放大后是干净的方格而不是模糊的插值 */
        g_gdi.SetStretchBltMode(pv->hdc, COLORONCOLOR);
        g_gdi.StretchBlt(pv->hdc, off_x, off_y, span_w, span_h, memdc, 0, 0, pv->cols,
                         pv->rows, SRCCOPY);
        g_gdi.SelectObject(memdc, old);
        g_gdi.DeleteDC(memdc);
    }

    /* 把当前倍数和位置写在标题栏，方便确认看到的是哪一块 */
    {
        char title[256];
        snprintf(title, sizeof(title),
                 "bf_run tape  %dx%d px  zoom %dx%s  base=%lld  "
                 "(wheel or +/- zoom, F fit, drag to resize)",
                 pv->cols, pv->rows, scale, pv->fit ? " (fit)" : "",
                 (long long)pv->base);
        SetWindowTextA(pv->hwnd, title);
    }
}

/*
 * 窗口过程：处理关窗、滚轮缩放、键盘缩放、拖动改变大小后的重绘。
 *
 * 这里只改状态（scale/fit），真正的重绘由 pixel_window_paint 完成并在
 * 下一帧或消息循环里发生 —— 避免在窗口过程里递归重绘。
 */
static LRESULT CALLBACK pixel_wndproc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp)
{
    PixelView *pv = (PixelView *)GetWindowLongPtrA(hwnd, GWLP_USERDATA);

    switch (msg) {
    case WM_CLOSE:
        /* 关窗不等于中止运行：只是不再显示（用户可能还想让它跑完） */
        ShowWindow(hwnd, SW_HIDE);
        return 0;
    case WM_DESTROY:
        return 0;
    case WM_ERASEBKGND:
        return 1; /* 背景由 paint 统一铺，避免闪烁 */
    case WM_PAINT: {
        PAINTSTRUCT ps;
        BeginPaint(hwnd, &ps);
        if (pv != NULL) {
            pixel_window_paint(pv);
        }
        EndPaint(hwnd, &ps);
        return 0;
    }
    case WM_SIZE:
        /* 拖动改变窗口大小：让画面跟着重新排布 */
        if (pv != NULL) {
            pv->fit = 1; /* 手动改过大小就回到自动铺满 */
            InvalidateRect(hwnd, NULL, FALSE);
        }
        return 0;
    case WM_MOUSEWHEEL:
        if (pv != NULL) {
            int delta = GET_WHEEL_DELTA_WPARAM(wp) / WHEEL_DELTA;
            int s = pv->scale + delta;
            if (s < PIXEL_MIN_SCALE) {
                s = PIXEL_MIN_SCALE;
            }
            if (s > PIXEL_MAX_SCALE) {
                s = PIXEL_MAX_SCALE;
            }
            pv->scale = s;
            pv->fit = 0; /* 手动缩放后不再自动铺满 */
            InvalidateRect(hwnd, NULL, FALSE);
        }
        return 0;
    case WM_KEYDOWN:
        if (pv != NULL) {
            if (wp == VK_ESCAPE) {
                ShowWindow(hwnd, SW_HIDE);
                return 0;
            }
            if (wp == VK_ADD || wp == VK_OEM_PLUS || wp == VK_UP ||
                wp == VK_RIGHT) {
                if (pv->scale < PIXEL_MAX_SCALE) {
                    pv->scale++;
                }
                pv->fit = 0;
                InvalidateRect(hwnd, NULL, FALSE);
                return 0;
            }
            if (wp == VK_SUBTRACT || wp == VK_OEM_MINUS || wp == VK_DOWN ||
                wp == VK_LEFT) {
                if (pv->scale > PIXEL_MIN_SCALE) {
                    pv->scale--;
                }
                pv->fit = 0;
                InvalidateRect(hwnd, NULL, FALSE);
                return 0;
            }
            if (wp == 'F' || wp == VK_HOME) {
                pv->fit = 1;
                InvalidateRect(hwnd, NULL, FALSE);
                return 0;
            }
        }
        break;
    default:
        break;
    }
    return DefWindowProcA(hwnd, msg, wp, lp);
}

/* 建窗口 + DIB；成功 0，失败 -1（已打印原因） */
static int pixel_window_open(PixelView *pv)
{
    static const char kClass[] = "bf_run_pixel_view";
    WNDCLASSA wc;
    RECT rc;
    BITMAPINFO bi;
    HINSTANCE inst = GetModuleHandleA(NULL);
    int scale;
    int off_x;
    int off_y;
    int span_w;
    int span_h;

    if (gdi_load() != 0) {
        return -1;
    }

    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = pixel_wndproc;
    wc.hInstance = inst;
    wc.lpszClassName = kClass;
    wc.hCursor = LoadCursorA(NULL, (LPCSTR)IDC_ARROW);
    wc.hbrBackground = (HBRUSH)g_gdi.GetStockObject(BLACK_BRUSH);
    if (RegisterClassA(&wc) == 0) {
        /* 已经注册过是正常的（多次运行/多视图），其它错误才报 */
        if (GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
            fprintf(stderr, "[bf_run] error: cannot register pixel window class\n");
            return -1;
        }
    }

    /*
     * 初始窗口大小：按默认倍数把整幅图铺开，但别超过屏幕的舒适尺寸。
     *
     * 磁带像素常常很小（几十 x 几十），1:1 显示会小到看不清，所以默认就
     * 放大到「刚好塞进一个合理窗口」的整数倍 —— 这就是「把像素放大一些」。
     */
    pv->fit = 0;
    pv->scale = 1;
    {
        int want_w = pv->cols;
        int want_h = pv->rows;
        int target = 900; /* 目标客户区边长上限 */
        while (want_w * (pv->scale + 1) <= target && want_h * (pv->scale + 1) <= target &&
               pv->scale < PIXEL_MAX_SCALE) {
            pv->scale++;
        }
        /* 图本身比目标还大时退回 1 倍，窗口按原尺寸给 */
        if (want_w * pv->scale > target || want_h * pv->scale > target) {
            pv->scale = 1;
        }
        pixel_layout(pv, want_w * pv->scale, want_h * pv->scale, &scale, &off_x, &off_y,
                     &span_w, &span_h);
    }

    rc.left = 0;
    rc.top = 0;
    rc.right = span_w;
    rc.bottom = span_h;
    AdjustWindowRect(&rc, WS_OVERLAPPEDWINDOW, FALSE);

    pv->hwnd = CreateWindowA(kClass, "bf_run tape", WS_OVERLAPPEDWINDOW,
                             CW_USEDEFAULT, CW_USEDEFAULT, rc.right - rc.left,
                             rc.bottom - rc.top, NULL, NULL, inst, NULL);
    if (pv->hwnd == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create pixel window\n");
        return -1;
    }
    /* 把 PixelView 挂到窗口上，窗口过程才能拿到 scale/fit */
    SetWindowLongPtrA(pv->hwnd, GWLP_USERDATA, (LONG_PTR)pv);

    pv->hdc = GetDC(pv->hwnd);
    if (pv->hdc == NULL) {
        fprintf(stderr, "[bf_run] error: cannot get window DC\n");
        DestroyWindow(pv->hwnd);
        pv->hwnd = NULL;
        return -1;
    }

    /* 32bpp 自顶向下 DIB：写入顺序直接就是显示顺序，省一次翻转。
       注意位图始终是**原始 cols x rows**，放大只在 StretchBlt 时做。 */
    memset(&bi, 0, sizeof(bi));
    bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bi.bmiHeader.biWidth = pv->cols;
    bi.bmiHeader.biHeight = -pv->rows; /* 负高度 = 自顶向下 */
    bi.bmiHeader.biPlanes = 1;
    bi.bmiHeader.biBitCount = 32;
    bi.bmiHeader.biCompression = BI_RGB;

    pv->dib = g_gdi.CreateDIBSection(pv->hdc, &bi, DIB_RGB_COLORS, &pv->dib_bits, NULL,
                                     0);
    if (pv->dib == NULL || pv->dib_bits == NULL) {
        fprintf(stderr, "[bf_run] error: cannot create DIB section\n");
        ReleaseDC(pv->hwnd, pv->hdc);
        DestroyWindow(pv->hwnd);
        pv->hwnd = NULL;
        pv->hdc = NULL;
        pv->dib = NULL;
        return -1;
    }

    ShowWindow(pv->hwnd, SW_SHOW);
    UpdateWindow(pv->hwnd);
    return 0;
}

/* 抽一次待处理的消息。窗口在长跑期间不抽消息会变成「无响应」。 */
static void pixel_pump(void)
{
    MSG msg;
    while (PeekMessageA(&msg, NULL, 0, 0, PM_REMOVE)) {
        TranslateMessage(&msg);
        DispatchMessageA(&msg);
    }
}

/* 把磁带写进 DIB，再缩放贴到窗口上。颜色来自 B、G、R 三个字节。 */
static void pixel_window_draw(PixelView *pv, const unsigned char *mem, size_t cap,
                              int64_t lo)
{
    unsigned char *bits = (unsigned char *)pv->dib_bits;
    int r;

    if (pv->hwnd == NULL || pv->dib_bits == NULL || bits == NULL) {
        return;
    }

    for (r = 0; r < pv->rows; r++) {
        unsigned char *dst = bits + (size_t)r * (size_t)pv->cols * 4;
        int c;
        for (c = 0; c < pv->cols; c++) {
            unsigned char b;
            unsigned char g;
            unsigned char rr;
            pixel_rgb(pv, mem, cap, lo, c, r, &b, &g, &rr);
            /* DIB 是 32bpp BGRA，顺序与磁带里的 B、G、R 一致 */
            dst[c * 4 + 0] = b;
            dst[c * 4 + 1] = g;
            dst[c * 4 + 2] = rr;
            dst[c * 4 + 3] = 0xFF;
        }
    }

    pixel_window_paint(pv);
    pixel_pump();
}

/*
 * 输入线程主体：收到 in_req 就读一个字节，把结果放进 in_result 再置 in_done。
 *
 * 这里用 fgetc 而不是原始 ReadFile：`-i` 指定的文件和 stdin 都走 stdio，
 * 保持与不显示窗口时完全一致的行为（包括 EOF 语义）。
 * 线程不做任何绘图，只碰 in_* 这几个字段，所以不需要额外加锁。
 */
static DWORD WINAPI pixel_in_thread_main(LPVOID param)
{
    PixelView *pv = (PixelView *)param;

    for (;;) {
        DWORD w = WaitForSingleObject(pv->in_req, INFINITE);
        if (w != WAIT_OBJECT_0 || pv->in_stop) {
            break;
        }
        {
            int c = fgetc(pv->in_file);
            pv->in_result = (c == EOF) ? -1 : c;
        }
        SetEvent(pv->in_done);
    }
    return 0;
}

/* 启动读线程；成功 0，失败 -1 */
static int pixel_in_start(PixelView *pv, FILE *in)
{
    pv->in_file = in;
    pv->in_result = -1;
    pv->in_stop = 0;
    pv->in_req = CreateEventA(NULL, FALSE, FALSE, NULL);  /* 自动重置 */
    pv->in_done = CreateEventA(NULL, FALSE, FALSE, NULL);
    if (pv->in_req == NULL || pv->in_done == NULL) {
        if (pv->in_req != NULL) {
            CloseHandle(pv->in_req);
            pv->in_req = NULL;
        }
        if (pv->in_done != NULL) {
            CloseHandle(pv->in_done);
            pv->in_done = NULL;
        }
        return -1;
    }
    pv->in_thread = CreateThread(NULL, 0, pixel_in_thread_main, pv, 0, NULL);
    if (pv->in_thread == NULL) {
        CloseHandle(pv->in_req);
        CloseHandle(pv->in_done);
        pv->in_req = NULL;
        pv->in_done = NULL;
        return -1;
    }
    return 0;
}

/*
 * 读一个字节，等待期间持续抽消息。
 *
 * 没有窗口/读线程时退回普通 fgetc（此时没有窗口会假死，没必要多线程）。
 * 有读线程时：发请求 -> 用 MsgWaitForMultipleObjects 等结果（顺带处理消息）
 * -> 取回字节。于是「程序卡在等输入」时窗口依然是活的：可以拖动、缩放、
 * 甚至把它藏起来。
 */
static int pixel_getc(PixelView *pv, FILE *in)
{
    if (pv == NULL || !pv->window || pv->in_thread == NULL) {
        return ib_getc(in);
    }

    SetEvent(pv->in_req);
    for (;;) {
        DWORD w = MsgWaitForMultipleObjects(1, &pv->in_done, FALSE, 100, QS_ALLINPUT);
        if (w == WAIT_OBJECT_0) {
            break; /* 读完了 */
        }
        if (w == WAIT_OBJECT_0 + 1) {
            pixel_pump(); /* 有窗口消息：处理掉，继续等 */
            continue;
        }
        if (w == WAIT_TIMEOUT) {
            pixel_pump(); /* 定期抽一下，保证窗口及时重绘 */
            continue;
        }
        break; /* WAIT_FAILED 等：别死循环 */
    }
    return pv->in_result;
}

/* 停掉读线程并释放句柄；可重复调用 */
static void pixel_in_stop(PixelView *pv)
{
    if (pv->in_thread != NULL) {
        pv->in_stop = 1;
        SetEvent(pv->in_req); /* 唤醒线程让它看到 in_stop */
        WaitForSingleObject(pv->in_thread, 5000);
        CloseHandle(pv->in_thread);
        pv->in_thread = NULL;
    }
    if (pv->in_req != NULL) {
        CloseHandle(pv->in_req);
        pv->in_req = NULL;
    }
    if (pv->in_done != NULL) {
        CloseHandle(pv->in_done);
        pv->in_done = NULL;
    }
}

/* 关闭窗口并释放 GDI 资源；可重复调用 */
static void pixel_window_close(PixelView *pv)
{
    if (pv->dib != NULL && g_gdi.loaded) {
        g_gdi.DeleteObject(pv->dib);
        pv->dib = NULL;
    }
    pv->dib_bits = NULL;
    if (pv->hdc != NULL) {
        ReleaseDC(pv->hwnd, pv->hdc);
        pv->hdc = NULL;
    }
    if (pv->hwnd != NULL) {
        DestroyWindow(pv->hwnd);
        pv->hwnd = NULL;
    }
}

#endif /* _WIN32 */

/* --------------------------------------------------------------------------
 * 对外接口
 * -------------------------------------------------------------------------- */

/*
 * 初始化像素视图。尺寸和输出目标由调用方在调用前填好（cols/rows/base/
 * every/bmp_path/window），这里只准备内部状态。
 *
 * 注意不要 memset 整个结构体 —— 调用方的输入字段会被一并清掉。
 * 返回 0 成功；-1 失败（已打印原因）。
 */
static int pixel_open(PixelView *pv, FILE *in)
{
    size_t n;
    double cells;

    pv->next_at = pv->every;
    pv->frames = 0;
    pv->prev = NULL;
#ifdef _WIN32
    pv->scale = 1;
    pv->fit = 0;
    pv->span_w = 0;
    pv->span_h = 0;
    pv->off_x = 0;
    pv->off_y = 0;
    pv->in_thread = NULL;
    pv->in_req = NULL;
    pv->in_done = NULL;
    pv->in_file = NULL;
#endif

    /* 一个像素吃 3 个磁带字节（B/G/R），上限按像素数算就够 */
    cells = (double)pv->cols * (double)pv->rows;
    if (cells > (double)((size_t)1 << 28)) {
        fprintf(stderr,
                "[bf_run] error: --pixel %dx%d is too large (%llu pixels; "
                "limit 268435456)\n",
                pv->cols, pv->rows, (unsigned long long)cells);
        return -1;
    }

    if (pv->window) {
#ifdef _WIN32
        if (pixel_window_open(pv) != 0) {
            return -1;
        }
        /*
         * 窗口建好后立刻挂上后台读线程：`,` 的阻塞读从此不在主线程上，
         * 等待输入期间窗口仍然可以拖动、缩放、重绘。
         * 线程建不起来不算致命 —— 退回主线程直接读，只是可能假死。
         */
        if (pixel_in_start(pv, in) != 0) {
            fprintf(stderr,
                    "[bf_run] warning: cannot start input thread; "
                    "the window may freeze while waiting for ',' input\n");
        }
#else
        fprintf(stderr,
                "[bf_run] error: --pixel-window is only supported on Windows; "
                "use --pixel-bmp instead\n");
        return -1;
#endif
    }

    /* 上一帧快照：每像素 3 字节（B/G/R），用来跳过「画面没变」的帧 */
    n = (size_t)pv->cols * (size_t)pv->rows * 3u;
    pv->prev = (unsigned char *)xmalloc(n);
    memset(pv->prev, 0, n); /* 磁带初始全 0，整幅画面也是黑的 */
    return 0;
}

/*
 * 渲染一帧。
 *
 * force=0 时先比上一帧，画面没变就整帧跳过 —— 长跑程序里绝大多数刷新点其实
 * 什么都没改，这一步能把绘图成本直接归零。比较的是三个颜色分量（prev 按
 * 像素存 B、G、R 三个字节），所以只改某一原色也能触发重绘。
 * force=1 用于收尾的最后一帧：必须画出来，否则终端/窗口会停在某个中间态上。
 * 计数的 frames 只统计真正画出去的帧，所以它反映的是实际绘图开销。
 */
static void pixel_render(PixelView *pv, const unsigned char *mem, size_t cap, int64_t lo,
                         int force)
{
    int changed = force;
    int r;

    if (!changed) {
        size_t i = 0;
        for (r = 0; r < pv->rows && !changed; r++) {
            int c;
            for (c = 0; c < pv->cols; c++, i += 3) {
                unsigned char b;
                unsigned char g;
                unsigned char rr;
                pixel_rgb(pv, mem, cap, lo, c, r, &b, &g, &rr);
                if (pv->prev[i] != b || pv->prev[i + 1] != g ||
                    pv->prev[i + 2] != rr) {
                    changed = 1;
                    break;
                }
            }
        }
        if (!changed) {
            return;
        }
    }

    /* 更新 prev（每像素 3 字节，B/G/R） */
    {
        size_t i = 0;
        for (r = 0; r < pv->rows; r++) {
            int c;
            for (c = 0; c < pv->cols; c++, i += 3) {
                pixel_rgb(pv, mem, cap, lo, c, r, &pv->prev[i], &pv->prev[i + 1],
                          &pv->prev[i + 2]);
            }
        }
    }

    if (pv->window) {
#ifdef _WIN32
        if (pv->hwnd != NULL && pv->dib_bits != NULL) {
            pixel_window_draw(pv, mem, cap, lo);
        }
#endif
    }
    pv->frames++;
}

/* 关闭所有视图资源；可重复调用 */
static void pixel_close(PixelView *pv)
{
#ifdef _WIN32
    /* 先停读线程，再拆窗口：线程可能正阻塞在 fgetc 上，而窗口过程还要用它 */
    if (pv->window) {
        pixel_in_stop(pv);
        pixel_window_close(pv);
    }
#endif
    if (pv->prev != NULL) {
        free(pv->prev);
        pv->prev = NULL;
    }
}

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
}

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
            if (cfg->fold && snap == NULL && pix == NULL && mem[off] > 1) {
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
                (unsigned long long)st->pixel_frames, load_seconds, parse_seconds,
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

int main(int argc, char **argv)
{
    Config cfg;
    Blob blob;
    ParseInfo pi;
    Op *ops = NULL;
    int32_t *bstack = NULL;
    Src src;
    Tape tape;
    OutBuf ob;
    RunStats st;
    Snapper snap;
    Snapper *snap_p = NULL;
    PixelView pix;
    PixelView *pix_p = NULL;
    Heat heat;
    Heat *heat_p = NULL;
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
#ifdef _WIN32
    if (cfg.linux_syscalls) _setmode(_fileno(stderr), _O_BINARY);
#endif

    memset(&heat, 0, sizeof(heat));
    if (cfg.heat_code != NULL || cfg.heat_mem != NULL || cfg.heat_ptr != NULL ||
        cfg.heat_region_map != NULL) {
        heat.want_code = (cfg.heat_code != NULL || cfg.heat_region_map != NULL);
        heat.want_mem = (cfg.heat_mem != NULL);
        heat.want_ptr = (cfg.heat_ptr != NULL);
        heat_p = &heat;
    }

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

    /* 自动识别 .bf / .bfc（按魔数），两条路都走同一份扫描与折叠代码 */
    src_open(&src, blob.data, blob.size);
    if (src.is_bfc && !(cfg.linux_syscalls && cfg.quiet)) {
        fprintf(stderr, "[bf_run] format    : compressed (.bfc), %llu bytes on disk\n",
                (unsigned long long)blob.size);
    }

    /* ---- 第一遍：统计 + 校验括号 ---- */
    t_parse0 = now_seconds();
    {
        int sr = scan_program(&src, cfg.fold, &pi);
        if (sr == -2) {
            fprintf(stderr, "[bf_run] parse error: corrupt .bfc stream: %s\n",
                    src.err ? src.err : "unknown");
            blob_free(&blob);
            return 2;
        }
        if (sr != 0) {
            report_bracket_error(&pi);
            blob_free(&blob);
            return 2;
        }
    }

    if (cfg.check_only) {
        parse_seconds = now_seconds() - t_parse0;
        print_check(&cfg, &pi, blob.size);
        fprintf(stderr, "[bf_run] check: %llu bytes scanned in %.3f s (load %.3f s)\n",
                (unsigned long long)blob.size, parse_seconds, load_seconds);
        src_close(&src);
        blob_free(&blob);
        return 0;
    }

    if (pi.n_ops > (size_t)INT32_MAX) {
        src_close(&src);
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
    heat.n_ops = pi.n_ops;
    if (heat_p != NULL && heat.want_code) {
        if (pi.n_ops > 0) {
            heat.op_len = (uint32_t *)xmalloc(pi.n_ops * sizeof(uint32_t));
            memset(heat.op_len, 0, pi.n_ops * sizeof(uint32_t));
            heat.op_exec = (uint64_t *)calloc(pi.n_ops, sizeof(uint64_t));
            if (heat.op_exec == NULL) {
                die(1, "out of memory (code heatmap: %llu ops)",
                    (unsigned long long)pi.n_ops);
            }
        }
    }
    /*
     * 第二遍要从头再读一次源码。先把第一遍持有的资源放掉（`.bfc` 那块
     * LZMA 解压缓冲），再重开 —— 否则两次解压的缓冲会叠加，白白多占几十 MB。
     */
    src_close(&src);
    src_open(&src, blob.data, blob.size);
    build_program(&src, cfg.fold, ops, pi.n_ops, bstack, heat.op_len);
    if (bstack != NULL) {
        free(bstack);
        bstack = NULL;
    }
    parse_seconds = now_seconds() - t_parse0;

    /* 程序正文已经不需要了：几百 MB 的映射立刻还给系统 */
    src_close(&src);
    blob_free(&blob);

    /* --heatmap 的默认输出目录尽早建好：别等跑完几十分钟才报目录错误 */
    if (cfg.heatmap_all && cfg.heat_dir != NULL) {
        if (mkdir_p(cfg.heat_dir) != 0) {
            die(1, "cannot create heatmap directory '%s': %s", cfg.heat_dir,
                strerror(errno));
        }
    }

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
    /* Linux syscall read uses the underlying descriptor. Keep stdio from
       reading ahead if a BF program also uses a plain ',' instruction. */
    if (cfg.linux_syscalls) setvbuf(inf, NULL, _IONBF, 0);

    ob.f = outf;
    ob.buf = (unsigned char *)xmalloc(IO_BUF_SIZE);
    ob.len = 0;
    ob.total = 0;

    /* ---- 可选：磁带快照 ---- */
    if (cfg.snapshot_dir != NULL) {
        snap.dir = cfg.snapshot_dir;
        snap.every = cfg.snapshot_every;
        snap.next_at = cfg.snapshot_every;
        snap.count = 0;
        snap.index = NULL;
        if (snap_open(&snap) != 0) {
            if (outf != stdout) {
                fclose(outf);
            }
            if (inf != stdin) {
                fclose(inf);
            }
            free(ob.buf);
            free(ops);
            return 1;
        }
        snap_p = &snap;
    }

    /* ---- 可选：像素视图 ---- */
    if (cfg.pixel) {
        pix.cols = cfg.pixel_cols;
        pix.rows = cfg.pixel_rows;
        pix.base = cfg.pixel_base;
        pix.bmp_path = cfg.pixel_bmp;
        pix.every = cfg.pixel_every;
        pix.window = cfg.pixel_window;
        if (pixel_open(&pix, inf) != 0) {
            if (snap_p != NULL) {
                snap_close(snap_p);
            }
            if (outf != stdout) {
                fclose(outf);
            }
            if (inf != stdin) {
                fclose(inf);
            }
            free(ob.buf);
            free(ops);
            return 1;
        }
        pix_p = &pix;
    }

    /* ---- 执行 ---- */
    exit_code = run_program(&cfg, ops, pi.n_ops, &tape, &ob, inf, &st, snap_p, pix_p,
                            heat_p);
    if (exit_code == 0 && st.guest_exited) exit_code = st.guest_status;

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

    /* ---- 可选：热力图收尾（合并指针差分，写 BMP / TSV） ---- */
    if (heat_p != NULL) {
        int heat_err = 0;
        heat_finalize(heat_p);
        if (cfg.heat_code != NULL) {
            if (heatmap_write_bmp_code(cfg.heat_code, heat_p, pi.n_cmd,
                                       cfg.heat_width) != 0) {
                heat_err = 1;
            }
        }
        if (cfg.heat_mem != NULL && heat_p->cap != 0) {
            size_t span = (size_t)(st.max_addr - st.min_addr + 1);
            const uint64_t *cells =
                heat_p->acc + (size_t)(st.min_addr - heat_p->lo);
            if (heatmap_write_bmp_cells(cfg.heat_mem, "memory", cells, span,
                                        cfg.heat_width) != 0) {
                heat_err = 1;
            }
        }
        if (cfg.heat_ptr != NULL && heat_p->cap != 0) {
            size_t span = (size_t)(st.max_addr - st.min_addr + 1);
            const uint64_t *cells =
                heat_p->ptr + (size_t)(st.min_addr - heat_p->lo);
            if (heatmap_write_bmp_cells(cfg.heat_ptr, "pointer", cells, span,
                                        cfg.heat_width) != 0) {
                heat_err = 1;
            }
        }
        if (cfg.heat_data != NULL) {
            if (heat_write_data(cfg.heat_data, heat_p, st.min_addr, st.max_addr) !=
                0) {
                heat_err = 1;
            }
        }
        if (cfg.heat_region_data != NULL) {
            if (heat_write_regions(cfg.heat_region_map, cfg.heat_region_data,
                                   heat_p, pi.n_cmd) != 0) {
                heat_err = 1;
            }
        }
        if (heat_err != 0 && exit_code == 0) {
            exit_code = 1;
        }
        if (!cfg.quiet && !cfg.stats_json) {
            if (cfg.heat_code != NULL) {
                fprintf(stderr,
                        "[bf_run] heatmap   : code %llu commands -> '%s'\n",
                        (unsigned long long)pi.n_cmd, cfg.heat_code);
            }
            if (cfg.heat_mem != NULL) {
                fprintf(stderr, "[bf_run] heatmap   : memory %lld..%lld -> '%s'\n",
                        (long long)st.min_addr, (long long)st.max_addr,
                        cfg.heat_mem);
            }
            if (cfg.heat_ptr != NULL) {
                fprintf(stderr, "[bf_run] heatmap   : pointer %lld..%lld -> '%s'\n",
                        (long long)st.min_addr, (long long)st.max_addr,
                        cfg.heat_ptr);
            }
            if (cfg.heat_data != NULL) {
                fprintf(stderr, "[bf_run] heatmap   : data -> '%s'\n", cfg.heat_data);
            }
            if (cfg.heat_region_data != NULL) {
                fprintf(stderr, "[bf_run] heatmap   : regions -> '%s'\n",
                        cfg.heat_region_data);
            }
        }
    }

    /* ---- 可选：像素视图收尾（写 BMP、最后一次渲染、还原终端） ---- */
    if (pix_p != NULL) {
        if (pix_p->bmp_path != NULL) {
            if (pixel_write_bmp(pix_p, tape.mem, tape.cap, tape.lo, pix_p->bmp_path) !=
                0) {
                if (exit_code == 0) {
                    exit_code = 1;
                }
            }
        }
        /* 画最后一帧，让窗口停在「跑完的样子」上，而不是最后一秒的中间态。
           force=1：即使画面和上一帧相同也画，否则短程序可能一帧都没画出来。 */
        if (pix_p->window) {
            pixel_render(pix_p, tape.mem, tape.cap, tape.lo, 1);
        }
        pixel_close(pix_p);
        /* 收尾那一帧也算进去了：统计要反映真实的绘图开销 */
        st.pixel_frames = pix_p->frames;
    }

    /* ---- 统计（永远写 stderr，绝不污染 stdout） ---- */
    print_stats(&cfg, &pi, &st, &tape, ob.total, parse_seconds, load_seconds);

    /* ---- 清理 ---- */
    if (snap_p != NULL) {
        snap_close(snap_p);
    }
    if (heat_p != NULL) {
        heat_free(heat_p);
    }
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
