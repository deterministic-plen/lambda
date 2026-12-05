#include "runtime.h"

#ifdef _WIN32
static unsigned char *g_gui_pixels;
static int g_gui_w, g_gui_h;

static LRESULT CALLBACK lambda_gui_wndproc(HWND hwnd, UINT msg,
                                           WPARAM wp, LPARAM lp) {
    switch (msg) {
    case WM_PAINT: {
        PAINTSTRUCT ps;
        HDC dc = BeginPaint(hwnd, &ps);
        BITMAPINFO bi;
        memset(&bi, 0, sizeof(bi));
        bi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bi.bmiHeader.biWidth = g_gui_w;
        bi.bmiHeader.biHeight = -g_gui_h;
        bi.bmiHeader.biPlanes = 1;
        bi.bmiHeader.biBitCount = 24;
        bi.bmiHeader.biCompression = BI_RGB;
        StretchDIBits(dc, 0, 0, g_gui_w, g_gui_h, 0, 0, g_gui_w, g_gui_h,
                      g_gui_pixels, &bi, DIB_RGB_COLORS, SRCCOPY);
        EndPaint(hwnd, &ps);
        return 0;
    }
    case WM_KEYDOWN:
        if (wp == VK_ESCAPE) PostQuitMessage(0);
        return 0;
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    default:
        (void)wp; (void)lp;
        return DefWindowProcA(hwnd, msg, wp, lp);
    }
}

void lambda_gui_show_native(Value *pxv, int64_t w, int64_t h) {
    g_gui_pixels = (unsigned char *)pxv->p;
    g_gui_w = (int)w;
    g_gui_h = (int)h;
    WNDCLASSA wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = lambda_gui_wndproc;
    wc.hInstance = GetModuleHandleA(NULL);
    wc.hCursor = LoadCursor(NULL, IDC_ARROW);
    wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
    wc.lpszClassName = "LambdaGUIWindow";
    if (!RegisterClassA(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
        fail("GUI: could not register window class");
    }
    RECT r = {0, 0, (LONG)w, (LONG)h};
    AdjustWindowRect(&r, WS_OVERLAPPEDWINDOW, FALSE);
    HWND hwnd = CreateWindowExA(0, "LambdaGUIWindow", "Lambda",
                                WS_OVERLAPPEDWINDOW, CW_USEDEFAULT,
                                CW_USEDEFAULT, r.right - r.left,
                                r.bottom - r.top, NULL, NULL,
                                GetModuleHandleA(NULL), NULL);
    if (!hwnd) fail("GUI: could not create window");
    ShowWindow(hwnd, SW_SHOW);
    UpdateWindow(hwnd);
    MSG msg;
    while (GetMessageA(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageA(&msg);
    }
}

#endif /* _WIN32 */

/* This translation unit intentionally defines nothing on non-Windows builds:
   gui_ppm.c only calls lambda_gui_show_native() there when _WIN32 is set, and
   the previous stub symbol was never referenced anywhere. */
