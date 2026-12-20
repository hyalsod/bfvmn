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
 *      两遍共用同一份源码和游程读取器，`.bfc` 只在加载时解压一次。
 *   3) 折叠相同的相邻 + - > <，预计算线性循环的每轮代价和目标偏移。
 *      常规执行还会缓存小型嵌套循环的输入、结果和步数（`--no-fold` 可关闭）。
 *      `+` 与 `-` 不互相抵消，`>` 与 `<` 不互相抵消 —— 因为抵消会让
 *      「折叠后步数 == 未折叠步数」失效（见第二节）。
 *   4) 操作数组是 8 字节定长结构（int32 载荷 + 1 字节操作码），
 *      热循环里 `switch` 一个稠密的小枚举，GCC 会编译成跳转表；
 *      热循环全程用局部变量维护 mem / cap / off，不碰函数指针、不碰结构体。
 *   5) 磁带用 calloc 几何增长；**扩容只拷贝真正被触及的区间**
 *      （区间外的字节一定是 0，拷贝它们纯属浪费）。
 *   6) 输出使用 64 KiB 缓冲。输入通过 fgetc 按需读取，支持交互式单行输入。
 *   7) 没有快照、像素或热力图的运行走专用热循环，syscall 仅在 I/O 处处理。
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
 *   快照会关掉循环的快速路径，因为它把整个循环折叠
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
 *   性能：开启热力图仍可折叠已访问区间内的线性循环。heat_note_transfer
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
 *   - 整段执行会跨过步数上限或磁带边界时，回退到原操作逐项执行。
 *
 * ----------------------------------------------------------------------------
 * 七、构建与用法
 * ----------------------------------------------------------------------------
 *   python stage0/build.py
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
#include "runner/common.inc"
#include "runner/program.inc"
#include "runner/tape_io.inc"
#include "runner/snapshot.inc"
#include "runner/pixel.inc"
#include "runner/heatmap.inc"
#include "runner/config.inc"
#include "runner/byte_loops.inc"
#include "runner/walk_loops.inc"
#include "runner/loop_cache.inc"
#include "runner/jit.inc"
#include "runner/jit_chunks.inc"
#include "runner/executor.inc"
#include "runner/reporting.inc"

int main(int argc, char **argv)
{
    Config cfg;
    Blob blob;
    ParseInfo pi;
    Op *ops = NULL;
    int32_t *bstack = NULL;
    Src src = {0};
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
    int scan_status;
    int single_pass = 0;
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
    cfg.prog_bytes = (uint64_t)blob.size;

    src.data = blob.data;
    src.size = blob.size;
    if (bfc_probe(blob.data, blob.size)) {
        const char *err = bfc_decode(&src, blob.data, blob.size);
        if (!(cfg.linux_syscalls && cfg.quiet)) {
            fprintf(stderr, "[bf_run] format    : compressed (.bfc), %llu bytes on disk\n",
                    (unsigned long long)blob.size);
        }
        if (err != NULL) {
            fprintf(stderr, "[bf_run] parse error: corrupt .bfc stream: %s\n", err);
            blob_free(&blob);
            return 2;
        }
    }
    load_seconds = now_seconds() - t_load0;

    /* ---- 第一遍：统计 + 校验括号 ---- */
    t_parse0 = now_seconds();
    single_pass = cfg.fast && cfg.fold && !cfg.check_only && heat_p == NULL &&
                  src.packed == NULL && src.size >= (1u << 20);
    if (single_pass)
        scan_status = build_program_single_pass(&src, &ops, &pi);
    else
        scan_status = scan_program(&src, cfg.fold, &pi);
    if (scan_status != 0) {
        if (scan_status == -2) fprintf(stderr, "[bf_run] parse error: corrupt .bfc stream\n");
        else report_bracket_error(&pi);
        free(src.decoded);
        blob_free(&blob);
        return 2;
    }

    if (cfg.check_only) {
        parse_seconds = now_seconds() - t_parse0;
        print_check(&cfg, &pi, blob.size);
        fprintf(stderr, "[bf_run] check: %llu bytes scanned in %.3f s (load %.3f s)\n",
                (unsigned long long)blob.size, parse_seconds, load_seconds);
        free(src.decoded);
        blob_free(&blob);
        return 0;
    }

    if (pi.n_ops > (size_t)INT32_MAX) {
        free(src.decoded);
        blob_free(&blob);
        die(1, "program too large: %llu folded ops (limit %lld)",
            (unsigned long long)pi.n_ops, (long long)INT32_MAX);
    }

    /* ---- 第二遍：发射操作 + 跳转表 ---- */
    if (!single_pass && pi.n_ops > 0) {
        ops = (Op *)xmalloc(pi.n_ops * sizeof(Op));
    }
    if (!single_pass && pi.max_depth > 0) {
        bstack = (int32_t *)xmalloc((size_t)pi.max_depth * sizeof(int32_t));
    }
    heat.n_ops = pi.n_ops;
    if (heat_p != NULL && heat.want_code) {
        if (pi.n_ops > 0) {
            heat.op_len = (uint32_t *)xmalloc(pi.n_ops * sizeof(uint32_t));
            heat.op_exec = (uint64_t *)calloc(pi.n_ops, sizeof(uint64_t));
            if (heat.op_exec == NULL) {
                die(1, "out of memory (code heatmap: %llu ops)",
                    (unsigned long long)pi.n_ops);
            }
        }
    }
    if (!single_pass) build_program(&src, cfg.fold, ops, pi.n_ops, bstack, heat.op_len);
    if (bstack != NULL) {
        free(bstack);
        bstack = NULL;
    }
    parse_seconds = now_seconds() - t_parse0;

    /* 程序正文已经不需要了：几百 MB 的映射立刻还给系统 */
    free(src.decoded);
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
