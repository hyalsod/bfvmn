/* Pixel BMP output and the optional Windows pixel window. */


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

